# -*- coding: utf-8 -*-
"""
[temperature_automation]
# MLX90632 I2C address
mlx_address=0x3A
# sensor/inference period in seconds
sample_period_s=1.0

"""
from __future__ import annotations

import math
import statistics
import time
import typing as t
import uuid
from contextlib import suppress
from threading import Event
from threading import RLock

import click
from msgspec import Meta
from msgspec.json import decode as json_decode
from msgspec.yaml import decode as yaml_decode
from pioreactor import bioreactor
from pioreactor import error_codes
from pioreactor import exc
from pioreactor import hardware
from pioreactor import structs
from pioreactor import types as pt
from pioreactor.automations import events
from pioreactor.automations.base import AutomationJob
from pioreactor.calibrations.registry import CalibrationProtocol
from pioreactor.calibrations.session_flow import fields
from pioreactor.calibrations.session_flow import SessionContext
from pioreactor.calibrations.session_flow import SessionStep
from pioreactor.calibrations.session_flow import StepRegistry
from pioreactor.calibrations.session_flow import steps
from pioreactor.calibrations.structured_session import CalibrationSession
from pioreactor.calibrations.structured_session import CalibrationStep
from pioreactor.calibrations.structured_session import load_calibration_session
from pioreactor.calibrations.structured_session import utc_iso_timestamp
from pioreactor.config import config
from pioreactor.estimators import ESTIMATOR_PATH
from pioreactor.pubsub import get_from_unit
from pioreactor.pubsub import post_into_unit
from pioreactor.pubsub import subscribe
from pioreactor.utils import clamp
from pioreactor.utils import is_pio_job_running
from pioreactor.utils import local_intermittent_storage
from pioreactor.utils import local_persistent_storage
from pioreactor.utils import whoami
from pioreactor.utils.job_manager import JobManager
from pioreactor.utils.pwm import PWM
from pioreactor.utils.streaming_calculations import PID
from pioreactor.utils.timing import current_utc_datestamp
from pioreactor.utils.timing import current_utc_datetime
from pioreactor.utils.timing import current_utc_timestamp
from pioreactor.utils.timing import RepeatedTimer
from pioreactor.whoami import get_assigned_experiment_name
from pioreactor.whoami import get_pioreactor_model
from pioreactor.whoami import get_testing_experiment_name
from pioreactor.whoami import get_unit_name


__plugin_name__ = "fir-temperature-automation"
__plugin_author__ = "Pioreactor"
__plugin_summary__ = (
    "Replaces temperature automation with FIR MLX/ambient/PCB estimation and thermostat bias trim."
)
__plugin_version__ = "0.2.16"


TEMPERATURE_FIR_DEVICE = "temperature_fir"

STABILIZATION_TARGET_ERROR_C = 0.15
STABILIZATION_WINDOW_S = 120.0
STABILIZATION_SAMPLE_INTERVAL_S = 5.0
STABILIZATION_MAX_SAMPLE_GAP_S = 15.0
STABILIZATION_TIMEOUT_S = 90 * 60
DANGER_ZONE_DUTY_CYCLE_REDUCTION_FACTOR = 0.9965

available_temperature_automations: dict[str, type["TemperatureAutomationJobFIR"]] = {}


class classproperty(property):
    def __get__(self, obj, objtype=None):
        return self.fget(objtype)


class FIRTemperatureEstimator(structs.EstimatorBase, kw_only=True, tag="fir_temperature_estimator"):

    w_obj: float
    w_amb: float
    w_pcb: float
    c: float
    tau_s: t.Annotated[float, Meta(gt=0)]
    k_vol: float = 0.0
    volume_ref_ml: t.Annotated[float, Meta(gt=0)] = 25.0

    user_bias_c: float = 0.0

    y: str = "temperature_c"


class _MockMLX90632:
    """Simple MLX stand-in for TESTING environments."""

    data_ready = True

    @property
    def object_temperature(self) -> float:
        return 25.0

    @property
    def ambient_temperature(self) -> float:
        return 24.0

    def reset_data_ready(self) -> None:
        return


class TemperatureAutomationJobFIR(AutomationJob):
    automation_name = "temperature_automation_base"
    job_name = "temperature_automation"

    published_settings: dict[str, pt.PublishableSetting] = {}

    latest_temperature = None
    previous_temperature = None
    _heater_limit_revision = 0

    @classproperty
    def MAX_TEMP_TO_REDUCE_HEATING(cls) -> float:
        return get_pioreactor_model().max_temp_to_reduce_heating

    @classproperty
    def MAX_TEMP_TO_DISABLE_HEATING(cls) -> float:
        return get_pioreactor_model().max_temp_to_disable_heating

    @classproperty
    def MAX_TEMP_TO_SHUTDOWN(cls) -> float:
        return get_pioreactor_model().max_temp_to_shutdown

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        if (
            hasattr(cls, "automation_name")
            and getattr(cls, "automation_name") != "temperature_automation_base"
        ):
            available_temperature_automations[cls.automation_name] = cls

    def __init__(
        self,
        unit: str,
        experiment: str,
        **kwargs,
    ) -> None:
        super().__init__(unit, experiment)

        self.add_to_published_settings(
            "temperature", {"datatype": "Temperature", "settable": False, "unit": "℃"}
        )

        self.add_to_published_settings(
            "heater_duty_cycle",
            {"datatype": "float", "settable": False, "unit": "%"},
        )

        self._exit_event = Event()
        self._heater_state_lock = RLock()

        if not hardware.is_heating_pcb_present():
            self.logger.error("Heating PCB must be attached to Pioreactor HAT")
            self.clean_up()
            raise exc.HardwareNotFoundError("Heating PCB must be attached to Pioreactor HAT")

        self._sample_period_s = config.getfloat("temperature_automation", "sample_period_s", fallback=1.0)
        if not math.isfinite(self._sample_period_s) or self._sample_period_s <= 0:
            raise ValueError("sample_period_s must be finite and positive.")
        self._mlx_address = int(config.get("temperature_automation", "mlx_address", fallback="0x3A"), 16)

        # Pausing changes applied power without losing the automation's requested power.
        self.heater_duty_cycle = 0.0
        self._requested_heater_duty_cycle = 0.0
        # Only a complete, safe sample can authorize power.
        self._heater_duty_limit = 0.0
        self.pwm = self.setup_pwm()

        self.heating_pcb_tmp_driver = self._setup_heating_pcb_tmp_sensor()
        self.mlx_driver = self._setup_mlx_driver(self._mlx_address)
        self.estimator = self._load_active_fir_estimator()
        self._liquid_temperature_estimate: float | None = None
        self._last_sample_monotonic: float | None = None

        self.latest_temperature_at = current_utc_datetime()

    def __post__init__(self) -> None:
        # Timers can execute the automation, so wait until the subclass is initialized.
        self.read_external_temperature_timer = RepeatedTimer(
            20,
            self._monitor_heater,
            job_name=self.job_name,
            run_immediately=False,
            logger=self.logger,
        )

        self.publish_temperature_timer = RepeatedTimer(
            max(0.25, float(self._sample_period_s)),
            self.infer_temperature,
            job_name=self.job_name,
            # on_init_to_ready supplies the first reading without racing this timer.
            run_immediately=False,
            logger=self.logger,
        )

        super().__post__init__()
        self.read_external_temperature_timer.start()
        self.publish_temperature_timer.start()

    def on_init_to_ready(self) -> None:
        self.infer_temperature()

    def on_disconnected(self) -> None:
        self._exit_event.set()
        # Stop the physical output before waiting for an in-flight automation or I2C read.
        if hasattr(self, "pwm"):
            try:
                self._inhibit_heating()
            except Exception as e:
                self.logger.debug(e, exc_info=True)
        super().on_disconnected()

        with suppress(AttributeError):
            self.publish_temperature_timer.cancel()
            self.read_external_temperature_timer.cancel()

        with suppress(AttributeError):
            with self._heater_state_lock:
                self.turn_off_heater()

    def on_sleeping(self) -> None:
        super().on_sleeping()
        self.publish_temperature_timer.pause()

    def sleeping(self) -> None:
        with self._heater_state_lock:
            try:
                self._set_heater_pwm(0)
            finally:
                super().sleeping()

    def on_sleeping_to_ready(self) -> None:
        super().on_sleeping_to_ready()
        self.publish_temperature_timer.unpause()

    def on_ready(self) -> None:
        super().on_ready()
        self._apply_heater()

    def _setup_heating_pcb_tmp_sensor(self):
        if whoami.is_testing_env():
            from pioreactor.utils.mock import MockTMP1075 as TMP1075
        else:
            from pioreactor.utils.temps import TMP1075  # type: ignore
        return TMP1075(address=hardware.get_temp_address())

    def _setup_mlx_driver(self, address: int):
        if whoami.is_testing_env():
            return _MockMLX90632()

        try:
            from pioreactor_precision_temperature_plugin import adafruit_mlx90632  # type: ignore
            import busio  # type: ignore
        except Exception as e:
            raise exc.HardwareNotFoundError(f"Unable to import MLX90632 dependencies: {e}")

        if not hardware.is_i2c_device_present(address):
            raise exc.HardwareNotFoundError(
                f"MLX90632 not found at address 0x{address:02X} on I2C bus. "
                "Check mlx_address and sensor wiring."
            )

        i2c = busio.I2C(hardware.get_scl_pin(), hardware.get_sda_pin())
        sensor = adafruit_mlx90632.MLX90632(i2c, address=address)
        with suppress(Exception):
            sensor.mode = adafruit_mlx90632.MODE_CONTINUOUS
            sensor.refresh_rate = adafruit_mlx90632.REFRESH_1HZ
        return sensor

    def _load_active_fir_estimator(self) -> FIRTemperatureEstimator:
        with local_persistent_storage("active_estimators") as storage:
            active_name = storage.get(TEMPERATURE_FIR_DEVICE)

        if active_name is None:
            raise ValueError("Estimator required to be active")

        estimator_path = ESTIMATOR_PATH / TEMPERATURE_FIR_DEVICE / f"{active_name}.yaml"
        if not estimator_path.exists():
            raise FileNotFoundError(
                f"No FIR estimator found at {estimator_path}. Copy the estimator YAML and set it active first."
            )

        return yaml_decode(estimator_path.read_bytes(), type=FIRTemperatureEstimator)

    def setup_pwm(self) -> PWM:
        heater_channel = hardware.get_heater_pwm_channel()
        pin = hardware.get_pwm_to_pin_map()[heater_channel]

        pwm = PWM(
            pin,
            16,
            unit=self.unit,
            experiment=self.experiment,
            pub_client=self.pub_client,
            logger=self.logger,
        )
        pwm.start(0)
        return pwm

    def turn_off_heater(self) -> None:
        try:
            self._update_heater(0)
        finally:
            self.pwm.clean_up()

        pwm = self.setup_pwm()
        pwm.change_duty_cycle(0)
        pwm.clean_up()

    def is_heater_pwm_locked(self) -> bool:
        return self.pwm.is_locked()

    def update_heater(self, new_duty_cycle: float) -> bool:
        if not self.pwm.is_locked():
            return self._update_heater(new_duty_cycle)
        return False

    def update_heater_with_delta(self, delta_duty_cycle: float) -> bool:
        with self._heater_state_lock:
            return self.update_heater(self._requested_heater_duty_cycle + delta_duty_cycle)

    def _update_heater(self, new_duty_cycle: float) -> bool:
        with self._heater_state_lock:
            if not math.isfinite(new_duty_cycle):
                self._inhibit_heating()
                raise ValueError("Heater duty cycle must be finite.")
            self._requested_heater_duty_cycle = clamp(
                0.0, round(float(new_duty_cycle), 2), self._heater_duty_limit
            )
            return self._apply_heater()

    def _inhibit_heating(self) -> None:
        with self._heater_state_lock:
            self._heater_limit_revision += 1
            self._heater_duty_limit = 0.0
            self._requested_heater_duty_cycle = 0.0
            self._apply_heater()

    def _sample_is_fresh(self) -> bool:
        # The sensor runs at 1 Hz. Allow a missed poll without cycling the heater.
        return self._last_sample_monotonic is not None and (
            time.monotonic() - self._last_sample_monotonic < 3 * max(1.0, self._sample_period_s)
        )

    def _apply_heater(self) -> bool:
        # Continuous FIR sensing does not require turning off the heater for inference.
        with self._heater_state_lock:
            if self._requested_heater_duty_cycle and not self._sample_is_fresh():
                # Do not resume a pre-pause or pre-fault command on a stale estimate.
                self._requested_heater_duty_cycle = 0.0
            heater_may_run = (
                self.state in (self.INIT, self.READY)
                and not self._shutdown_started
                and not self._exit_event.is_set()
            )
            return self._set_heater_pwm(self._requested_heater_duty_cycle if heater_may_run else 0.0)

    def _set_heater_pwm(self, duty_cycle: float) -> bool:
        if self.pwm.is_cleaned_up:
            return False

        try:
            self.pwm.change_duty_cycle(duty_cycle)
        except (ValueError, exc.PWMError):
            if self.pwm.is_cleaned_up:
                return False
            raise
        self.heater_duty_cycle = duty_cycle

        if self.heater_duty_cycle == 0.0:
            with local_intermittent_storage("temperature_and_heating") as cache:
                cache["last_heating_timestamp"] = current_utc_timestamp()

        return True

    def _read_heating_pcb_temperature(self) -> float:
        samples = 5
        running_sum = 0.0

        try:
            for _ in range(samples):
                running_sum += self.heating_pcb_tmp_driver.get_temperature()
                time.sleep(0.05)
        except OSError as e:
            self.logger.debug(e, exc_info=True)
            raise exc.HardwareNotFoundError(
                "Is the Heating PCB attached to the Pioreactor HAT? Unable to find temperature sensor."
            )

        averaged_temp = running_sum / samples
        with local_intermittent_storage("temperature_and_heating") as cache:
            cache["heating_pcb_temperature"] = averaged_temp
            cache["heating_pcb_temperature_at"] = current_utc_timestamp()

        return averaged_temp

    def _check_if_exceeds_max_temp(self, temp: float) -> float:
        if not math.isfinite(temp):
            raise ValueError("Invalid heating PCB temperature.")
        if temp > self.MAX_TEMP_TO_DISABLE_HEATING:
            self._inhibit_heating()

        if temp > self.MAX_TEMP_TO_SHUTDOWN:
            self.logger.error(
                f"Temperature of heating surface exceeded {self.MAX_TEMP_TO_SHUTDOWN}℃ (currently {temp}℃). Shutting down Raspberry Pi to prevent damage."
            )
            self.blink_error_code(error_codes.PCB_TEMPERATURE_TOO_HIGH)
            from subprocess import call

            call("sudo shutdown now --poweroff", shell=True)

        elif temp > self.MAX_TEMP_TO_DISABLE_HEATING:
            self.blink_error_code(error_codes.PCB_TEMPERATURE_TOO_HIGH)
            self.logger.warning(
                f"Temperature of heating surface exceeded {self.MAX_TEMP_TO_DISABLE_HEATING}℃ (currently {temp}℃). Forcing heater to 0%."
            )

        elif temp > self.MAX_TEMP_TO_REDUCE_HEATING:
            self.logger.debug(
                f"Temperature of heating surface exceeded {self.MAX_TEMP_TO_REDUCE_HEATING}℃ (currently {temp}℃). Reducing heater slightly."
            )
            with self._heater_state_lock:
                self._heater_limit_revision += 1
                self._heater_duty_limit = round(
                    self._requested_heater_duty_cycle * DANGER_ZONE_DUTY_CYCLE_REDUCTION_FACTOR, 2
                )
                self._update_heater(self._heater_duty_limit)

        return temp

    def _monitor_heater(self) -> None:
        # Independent of the inference timer, which could be blocked in a sensor read.
        if self.heater_duty_cycle and not self._sample_is_fresh():
            self._inhibit_heating()
            self.logger.warning("Temperature sampling stalled. Heating disabled.")
        try:
            self.read_heating_pcb_temperature()
        except Exception:
            self._inhibit_heating()
            raise

    def read_heating_pcb_temperature(self) -> float:
        return self._check_if_exceeds_max_temp(self._read_heating_pcb_temperature())

    def _read_mlx(self) -> tuple[float, float] | None:
        if hasattr(self.mlx_driver, "data_ready") and not self.mlx_driver.data_ready:
            return None

        obj_temp = float(self.mlx_driver.object_temperature)
        amb_temp = float(self.mlx_driver.ambient_temperature)

        self.mlx_driver.reset_data_ready()

        if not (math.isfinite(obj_temp) and math.isfinite(amb_temp)):
            return None

        return obj_temp, amb_temp

    def _compute_unlagged_temperature(
        self, mlx_object_temp: float, mlx_ambient_temp: float, pcb_temp: float, volume_ml: float
    ) -> float:
        est = self.estimator
        volume_correction = est.k_vol * (volume_ml - est.volume_ref_ml)
        return (
            est.w_obj * mlx_object_temp
            + est.w_amb * mlx_ambient_temp
            + est.w_pcb * pcb_temp
            + est.c
            + volume_correction
            + est.user_bias_c
        )

    def _apply_lag(self, unlagged_temp: float, volume_ml: float) -> float:
        now = time.monotonic()

        if self._liquid_temperature_estimate is None or self._last_sample_monotonic is None:
            self._liquid_temperature_estimate = unlagged_temp
            self._last_sample_monotonic = now
            return unlagged_temp

        dt = max(0.001, now - self._last_sample_monotonic)
        # tau_s is the lag at the reference volume. An empty vial has no liquid lag to infer.
        tau_s = self.estimator.tau_s
        if volume_ml > 0:
            tau_s *= volume_ml / self.estimator.volume_ref_ml
        alpha = 1.0 - math.exp(-dt / max(0.001, tau_s))

        self._liquid_temperature_estimate = self._liquid_temperature_estimate + alpha * (
            unlagged_temp - self._liquid_temperature_estimate
        )
        self._last_sample_monotonic = now

        if not math.isfinite(self._liquid_temperature_estimate):
            self._liquid_temperature_estimate = unlagged_temp

        return self._liquid_temperature_estimate

    def infer_temperature(self) -> None:
        try:
            limit_revision = self._heater_limit_revision
            reading = self._read_mlx()
            if reading is None:
                if self._heater_duty_limit and not self._sample_is_fresh():
                    self._inhibit_heating()
                    self.logger.warning(
                        "No fresh MLX90632 reading. Heating disabled until a valid sample arrives."
                    )
                return

            pcb_temp = self.read_heating_pcb_temperature()
            mlx_object_temp, mlx_ambient_temp = reading
            volume_ml = bioreactor.get_bioreactor_value(self.experiment, "current_volume_ml")
            unlagged = self._compute_unlagged_temperature(
                mlx_object_temp, mlx_ambient_temp, pcb_temp, volume_ml
            )
            if not math.isfinite(unlagged):
                raise ValueError("Invalid liquid temperature estimate.")
            inferred_temperature = self._apply_lag(unlagged, volume_ml)

            self.temperature = structs.Temperature(
                temperature=round(inferred_temperature, 3),
                timestamp=current_utc_datetime(),
            )
            if pcb_temp <= self.MAX_TEMP_TO_REDUCE_HEATING:
                with self._heater_state_lock:
                    # An older sample cannot undo a newer safety decision by the independent timer.
                    if self._heater_limit_revision == limit_revision:
                        self._heater_duty_limit = 100.0
            self._set_latest_temperature(self.temperature)
        except Exception as e:
            self._inhibit_heating()
            self.logger.debug(e, exc_info=True)
            self.logger.error(e)

    def _set_latest_temperature(self, temperature: structs.Temperature) -> None:
        self.previous_temperature = self.latest_temperature
        self.latest_temperature = temperature.temperature
        self.latest_temperature_at = temperature.timestamp

        if self.state == self.READY or self.state == self.INIT:
            event = self.run_once(wait_for_ready=False, allowed_states=(self.READY, self.INIT))
            if isinstance(event, events.ErrorOccurred):
                self._inhibit_heating()

    def execute(self) -> structs.AutomationEvent | None:
        return None


class Thermostat(TemperatureAutomationJobFIR):
    automation_name = "thermostat"
    published_settings = {
        "target_temperature": {"datatype": "float", "unit": "℃", "settable": True},
    }

    @classproperty
    def MAX_TARGET_TEMP(cls) -> float:
        return get_pioreactor_model().max_temp_to_reduce_heating

    def __init__(self, target_temperature: float | str, **kwargs) -> None:
        super().__init__(**kwargs)

        self.pid = PID(
            Kp=config.getfloat("temperature_automation.thermostat", "Kp"),
            Ki=config.getfloat("temperature_automation.thermostat", "Ki"),
            Kd=config.getfloat("temperature_automation.thermostat", "Kd"),
            setpoint=None,
            unit=self.unit,
            experiment=self.experiment,
            job_name=self.job_name,
            target_name="temperature",
            output_limits=(-2.5, 2.5),
            derivative_smoothing=0.925,
            pub_client=self.pub_client,
        )

        self.set_target_temperature(target_temperature)

    def on_init_to_ready(self) -> None:
        super().on_init_to_ready()
        if not is_pio_job_running("stirring"):
            self.logger.warning("It's recommended to have stirring on when using the thermostat.")

    def on_disconnected(self) -> None:
        super().on_disconnected()
        with suppress(AttributeError):
            self.pid.clean_up()

    def _clamp_target_temperature(self, target_temperature: float) -> float:
        if target_temperature > self.MAX_TARGET_TEMP:
            self.logger.warning(
                f"Values over {self.MAX_TARGET_TEMP}℃ are not supported. Setting to {self.MAX_TARGET_TEMP}℃."
            )
        return clamp(0.0, target_temperature, self.MAX_TARGET_TEMP)

    def set_target_temperature(self, target_temperature: float | str) -> None:
        target_temperature = float(target_temperature)
        if not math.isfinite(target_temperature):
            raise ValueError("Target temperature must be finite.")
        self.target_temperature = self._clamp_target_temperature(target_temperature)
        self.pid.set_setpoint(self.target_temperature)

    def execute(self) -> None:
        assert self.latest_temperature is not None
        output = self.pid.update(self.latest_temperature, dt=self._sample_period_s)
        self.update_heater_with_delta(output)

        return


class OnlyRecordTemperature(TemperatureAutomationJobFIR):
    automation_name = "only_record_temperature"

    def execute(self) -> None:
        return None


def start_temperature_automation(
    automation_name: str,
    unit: str | None = None,
    experiment: str | None = None,
    **kwargs,
) -> TemperatureAutomationJobFIR:
    unit = unit or get_unit_name()
    experiment = experiment or get_assigned_experiment_name(unit)

    try:
        klass = available_temperature_automations[automation_name]
    except KeyError:
        raise KeyError(
            f"Unable to find {automation_name}. Available automations are {list(available_temperature_automations.keys())}"
        )

    if "skip_first_run" in kwargs:
        del kwargs["skip_first_run"]

    return klass(
        unit=unit,
        experiment=experiment,
        automation_name=automation_name,
        **kwargs,
    )


@click.command(
    name="temperature_automation",
    context_settings=dict(ignore_unknown_options=True, allow_extra_args=True),
)
@click.option(
    "--automation-name",
    help="set the automation of the system: thermostat, etc.",
    required=True,
)
@click.pass_context
def click_temperature_automation(ctx, automation_name):
    with start_temperature_automation(
        automation_name=automation_name,
        **{ctx.args[i][2:].replace("-", "_"): ctx.args[i + 1] for i in range(0, len(ctx.args), 2)},
    ) as ta:
        ta.block_until_disconnected()


def _load_active_fir_estimator() -> FIRTemperatureEstimator:
    with local_persistent_storage("active_estimators") as storage:
        estimator_name = storage.get(TEMPERATURE_FIR_DEVICE)

    if estimator_name is None:
        raise ValueError("Estimator required to be active")

    estimator_path = ESTIMATOR_PATH / TEMPERATURE_FIR_DEVICE / f"{estimator_name}.yaml"
    if not estimator_path.exists():
        raise FileNotFoundError(
            f"No active FIR estimator found at {estimator_path}. Copy the base estimator YAML and set it active."
        )

    return yaml_decode(estimator_path.read_bytes(), type=FIRTemperatureEstimator)


def _submit_trim_task(endpoint: str, payload: dict[str, t.Any]) -> None:
    """A 202 only queues the command. Check its terminal result before starting the next job."""
    unit = get_unit_name()
    response = post_into_unit(unit, endpoint, json=payload, timeout=8)
    if not response.ok:
        raise ValueError(f"Job request failed with HTTP {response.status_code}.")

    result_path = response.json()["result_url_path"]
    deadline = time.monotonic() + 12.0
    while time.monotonic() < deadline:
        response = get_from_unit(unit, result_path, timeout=3)
        response.raise_for_status()
        task = response.json()
        match task:
            case {"status": "pending" | "running"}:
                time.sleep(0.1)
            case {"status": "succeeded", "result": True | {"ok": True}}:
                return
            case {"status": "succeeded", "result": {"error": str(error)}}:
                # A completed worker task can still report a failed process launch.
                raise ValueError(error)
            case _:
                raise ValueError(task.get("error") or "Job request failed.")
    raise TimeoutError("Timed out waiting for the job request to finish.")


def _running_trim_jobs(job_source: str) -> set[str]:
    # A crashed process can leave an open history row. Check its current ID, too.
    with JobManager() as jobs:
        return {
            name
            for job_id, name, _, source, *_ in jobs.list_job_history(running_only=True)
            if source == job_source and jobs.get_running_job_id(name) == job_id
        }


def _start_bias_trim_job(data: t.Mapping[str, t.Any], job: str, options: dict[str, t.Any]) -> None:
    source = data["job_source"]
    _submit_trim_task(
        f"/unit_api/jobs/run/job_name/{job}",
        {
            "args": [],
            "options": options,
            "env": {"EXPERIMENT": data["experiment"], "JOB_SOURCE": source},
            "config_overrides": [],
        },
    )


def _stop_bias_trim_jobs(data: t.Mapping[str, t.Any]) -> None:
    job_source = data.get("job_source")
    if job_source is None:
        return
    try:
        _submit_trim_task("/unit_api/jobs/stop", {"job_source": job_source})
        # The stop task sends a signal. Wait for resource cleanup before reporting success.
        deadline = time.monotonic() + 8.0
        while _running_trim_jobs(job_source):
            if time.monotonic() >= deadline:
                raise TimeoutError("Trim jobs are still running.")
            time.sleep(0.1)
    except Exception as e:
        raise ValueError(f"Unable to stop trim jobs: {e}") from e


def _fetch_current_temperature(unit: str, experiment: str) -> structs.Temperature | None:
    topic = f"pioreactor/{unit}/{experiment}/temperature_automation/temperature"
    message = subscribe(topic, timeout=5.0, allow_retained=True)
    if message is None or not message.payload:
        return None

    return json_decode(message.payload, type=structs.Temperature)


def _now_ts() -> float:
    return current_utc_datetime().timestamp()


def _update_stabilization_state(
    ctx: SessionContext, history: list[dict[str, float]], target_temperature: float
) -> None:
    latest_temperature = history[-1]["temperature"]
    lower = target_temperature - STABILIZATION_TARGET_ERROR_C
    upper = target_temperature + STABILIZATION_TARGET_ERROR_C
    # Only uninterrupted in-range observations contribute to the hold time.
    if not all(lower <= row["temperature"] <= upper for row in history):
        history = []
    elapsed = history[-1]["ts"] - history[0]["ts"] if history else 0.0
    is_stable = elapsed >= STABILIZATION_WINDOW_S

    if is_stable:
        status_message = "Temperature has remained within the target range for two minutes."
    elif not history:
        status_message = "Waiting for the temperature to reach the target range."
    else:
        status_message = "Holding near the target. This page advances automatically after two minutes."

    ctx.data["stability_history"] = history
    ctx.data["latest_estimated_temperature"] = latest_temperature
    ctx.data["latest_abs_error"] = abs(latest_temperature - target_temperature)
    ctx.data["stabilization_status_message"] = status_message
    ctx.data["is_stable"] = is_stable


def _mark_failed_and_stop(ctx: SessionContext, error_message: str) -> None:
    try:
        _stop_bias_trim_jobs(ctx.data)
    except Exception as exc:
        error_message += f" Cleanup failed: {exc}"
    ctx.session.status = "failed"
    ctx.session.error = error_message
    ctx.session.step_id = "ended"


def _check_trim_jobs(ctx: SessionContext) -> bool:
    try:
        missing = {"stirring", "temperature_automation"} - _running_trim_jobs(ctx.data["job_source"])
    except Exception as e:
        _mark_failed_and_stop(ctx, f"Unable to check trim jobs: {e}")
        return False
    if missing:
        _mark_failed_and_stop(ctx, f"Trim jobs stopped unexpectedly: {', '.join(sorted(missing))}.")
        return False
    return True


def _default_bias_trim_name(base_estimator_name: str) -> str:
    return f"{base_estimator_name}-bias-trim-{current_utc_datestamp()}"


def start_fir_temperature_bias_trim_session(target_device: str) -> CalibrationSession:
    if target_device != TEMPERATURE_FIR_DEVICE:
        raise ValueError(f"Target device must be {TEMPERATURE_FIR_DEVICE}.")

    session_id = str(uuid.uuid4())
    now = utc_iso_timestamp()

    return CalibrationSession(
        session_id=session_id,
        protocol_name=FIRTemperatureBiasTrimProtocol.protocol_name,
        target_device=target_device,
        status="in_progress",
        step_id=BiasTrimIntroStep.step_id,
        data={
            "unit": get_unit_name(),
            "experiment": get_testing_experiment_name(),
            "started_at_ts": _now_ts(),
        },
        created_at=now,
        updated_at=now,
    )


class BiasTrimIntroStep(SessionStep):
    step_id = "intro"

    def render(self, ctx: SessionContext) -> CalibrationStep:
        return steps.info(
            "FIR temperature bias trim",
            "This flow runs thermostat control to a target temperature, waits for stabilization, and then computes a single-point user bias from your probe reading.",
        )

    def advance(self, ctx: SessionContext) -> SessionStep | None:
        return BiasTrimTargetStep()


class BiasTrimTargetStep(SessionStep):
    step_id = "target"

    def render(self, ctx: SessionContext) -> CalibrationStep:
        default_target = float(ctx.data.get("target_temperature", 37.0))
        max_target = get_pioreactor_model().max_temp_to_reduce_heating
        return steps.form(
            "Target temperature",
            "Use the same liquid volume as your experiment, then enter the target temperature to center the bias trim around.",
            [
                fields.float(
                    "target_temperature",
                    label="Target temperature (℃)",
                    default=default_target,
                    minimum=0.0,
                    maximum=max_target,
                )
            ],
        )

    def advance(self, ctx: SessionContext) -> SessionStep | None:
        target_temperature = ctx.inputs.float("target_temperature")
        ctx.data["target_temperature"] = target_temperature

        if "job_source" not in ctx.data:
            # Record ownership before sending either request, including on a lost response.
            ctx.data["job_source"] = f"fir_bias_trim_{ctx.session.session_id}"
            try:
                _start_bias_trim_job(ctx.data, "stirring", {})
                current = load_calibration_session(ctx.session.session_id)
                if current is not None and current.status == "aborted":
                    # The session executor handles cleanup when it observes the abort.
                    return None
                if "stirring" not in _running_trim_jobs(ctx.data["job_source"]):
                    raise ValueError("`stirring` is not running for this trim.")
                _start_bias_trim_job(
                    ctx.data,
                    "temperature_automation",
                    {"automation_name": "thermostat", "target_temperature": target_temperature},
                )
            except Exception as e:
                _mark_failed_and_stop(ctx, f"Unable to start bias trim: {e}")
                return None

        # Stirring can exit while the thermostat is starting. Verify the pair together.
        if not _check_trim_jobs(ctx):
            return None
        ctx.data["stabilization_started_at_ts"] = _now_ts()
        return BiasTrimStabilizeStep()


class BiasTrimStabilizeStep(SessionStep):
    step_id = "stabilize"

    def render(self, ctx: SessionContext) -> CalibrationStep:
        target_temperature = float(ctx.data.get("target_temperature", 37.0))
        latest = ctx.data.get("latest_estimated_temperature")
        latest_error = ctx.data.get("latest_abs_error")
        status_message = ctx.data.get("stabilization_status_message")

        status_lines = [
            f"Waiting for a stable temperature near {target_temperature:.2f}℃. This may take a few minutes.",
            "The estimate must stay within ±0.15℃ of the target for two continuous minutes. "
            "Leaving that range restarts the timer.",
        ]
        if isinstance(status_message, str):
            status_lines.append(status_message)
        if isinstance(latest, (int, float)):
            status_lines.append(f"Latest estimate: {float(latest):.2f}℃")
        if isinstance(latest_error, (int, float)):
            status_lines.append(f"Distance from target: {float(latest_error):.2f}℃")

        step = steps.wait(
            "Waiting for stable temperature",
            "\n\n".join(status_lines),
            poll_interval_s=STABILIZATION_SAMPLE_INTERVAL_S,
        )

        step.metadata = {
            "image": {
                "src": "/static/svgs/vial-stirbar-heated.svg",
                "alt": "Stirring and heating.",
                "caption": "Stirring and heating started, waiting for stabilization.",
            }
        }

        return step

    def _check_once(self, ctx: SessionContext) -> bool:
        # A reading counts only once, at its sensor timestamp. Retained MQTT
        # messages must never manufacture a stable window when a sensor stops.
        now = _now_ts()
        if now - float(ctx.data["stabilization_started_at_ts"]) >= STABILIZATION_TIMEOUT_S:
            _mark_failed_and_stop(ctx, "Timed out waiting for stable temperature (90 minutes).")
            return False

        if not _check_trim_jobs(ctx):
            return False
        reading = _fetch_current_temperature(str(ctx.data["unit"]), str(ctx.data["experiment"]))
        now = _now_ts()
        history = ctx.data.get("stability_history", [])
        if (
            reading is None
            or not math.isfinite(reading.temperature)
            or not 0 <= now - reading.timestamp.timestamp() <= STABILIZATION_MAX_SAMPLE_GAP_S
            or reading.timestamp.timestamp() < float(ctx.data["stabilization_started_at_ts"])
        ):
            ctx.data["stability_history"] = []
            ctx.data["is_stable"] = False
            ctx.data["stabilization_status_message"] = "Waiting for fresh sensor readings."
            return False

        timestamp = reading.timestamp.timestamp()
        if history and timestamp <= history[-1]["ts"]:
            return False
        if history and timestamp - history[-1]["ts"] > STABILIZATION_MAX_SAMPLE_GAP_S:
            history = []
        history.append({"ts": timestamp, "temperature": reading.temperature})
        # Keep the single sample just before the window boundary to prove that
        # observations span the entire duration, even with polling jitter.
        while len(history) > 1 and history[1]["ts"] <= timestamp - STABILIZATION_WINDOW_S:
            history.pop(0)
        _update_stabilization_state(ctx, history, float(ctx.data["target_temperature"]))
        if ctx.data["is_stable"]:
            ctx.data["stable_temperature_estimate"] = statistics.median(row["temperature"] for row in history)
            return True
        return False

    def advance(self, ctx: SessionContext) -> SessionStep | None:
        if self._check_once(ctx):
            return BiasTrimProbeStep()
        return None


class BiasTrimProbeStep(SessionStep):
    step_id = "probe"

    def render(self, ctx: SessionContext) -> CalibrationStep:
        estimated = float(
            ctx.data.get("stable_temperature_estimate", ctx.data.get("latest_estimated_temperature", 0.0))
        )
        return steps.form(
            "Enter measured temperature",
            (
                f"Estimated stabilized temperature is {estimated:.3f}℃. "
                "Heating and stirring are still running. Measure the liquid with your external probe, "
                "then enter its settled reading. Continue saves the trim and stops heating and stirring."
            ),
            [fields.float("measured_temperature", label="Measured temperature (℃)")],
        )

    def advance(self, ctx: SessionContext) -> SessionStep | None:
        if not _check_trim_jobs(ctx):
            return None
        measured_temperature = ctx.inputs.float("measured_temperature")
        if not math.isfinite(measured_temperature):
            raise ValueError("Enter a finite measured temperature.")
        reading = _fetch_current_temperature(str(ctx.data["unit"]), str(ctx.data["experiment"]))
        if (
            reading is None
            or not math.isfinite(reading.temperature)
            or not 0 <= _now_ts() - reading.timestamp.timestamp() <= STABILIZATION_MAX_SAMPLE_GAP_S
        ):
            raise ValueError("No fresh temperature reading. Check the sensor before submitting again.")
        estimated_temperature = reading.temperature
        if abs(estimated_temperature - float(ctx.data["target_temperature"])) > STABILIZATION_TARGET_ERROR_C:
            raise ValueError(
                f"Current temperature is {estimated_temperature:.2f}℃, outside the target range. "
                "Your trim has not been saved. Check the temperature before submitting again."
            )

        try:
            base = _load_active_fir_estimator()
        except Exception as e:
            _mark_failed_and_stop(ctx, f"Unable to load active FIR estimator: {e}")
            return None

        user_bias_c = base.user_bias_c + measured_temperature - estimated_temperature
        new_name = _default_bias_trim_name(base.estimator_name)

        adjusted = FIRTemperatureEstimator(
            estimator_name=new_name,
            calibrated_on_pioreactor_unit=get_unit_name(),
            created_at=current_utc_datetime(),
            w_obj=base.w_obj,
            w_amb=base.w_amb,
            w_pcb=base.w_pcb,
            c=base.c,
            tau_s=base.tau_s,
            k_vol=base.k_vol,
            volume_ref_ml=base.volume_ref_ml,
            user_bias_c=user_bias_c,
            y=base.y,
        )

        try:
            _stop_bias_trim_jobs(ctx.data)
            save_result = ctx.store_estimator(adjusted, TEMPERATURE_FIR_DEVICE)
            saved_path = save_result["path"]
            if not isinstance(saved_path, str):
                raise ValueError("Estimator save did not return a path.")
            path = saved_path
        except Exception as e:
            _mark_failed_and_stop(ctx, f"Unable to save adjusted estimator: {e}")
            return None

        ctx.complete(
            {
                "title": "FIR bias trim saved.",
                "device": TEMPERATURE_FIR_DEVICE,
                "base_estimator_name": base.estimator_name,
                "estimator_name": adjusted.estimator_name,
                "saved_path": path,
                "measured_temperature": measured_temperature,
                "estimated_temperature": estimated_temperature,
                "user_bias_c": user_bias_c,
            }
        )
        return None


_FIR_BIAS_TRIM_STEPS: StepRegistry = {
    BiasTrimIntroStep.step_id: BiasTrimIntroStep,
    BiasTrimTargetStep.step_id: BiasTrimTargetStep,
    BiasTrimStabilizeStep.step_id: BiasTrimStabilizeStep,
    BiasTrimProbeStep.step_id: BiasTrimProbeStep,
}


class FIRTemperatureBiasTrimProtocol(CalibrationProtocol[str]):
    protocol_name = "fir_temperature_bias_trim"
    target_device = [TEMPERATURE_FIR_DEVICE]
    title = "FIR temperature one-point bias trim"
    description = "Heat to a target, stabilize, then trim a single bias against an external probe."
    requirements = (
        "Plugin pioreactor_precision_temperature_plugin installed.",
        "External temperature probe for the final measurement.",
        "Vial with water or media, with a stir bar.",
    )
    step_registry = _FIR_BIAS_TRIM_STEPS
    priority = 2

    @classmethod
    def start_session(cls, target_device: str) -> CalibrationSession:
        return start_fir_temperature_bias_trim_session(target_device)

    def run(self, target_device: str):
        raise ValueError("Use the session flow (UI) for fir_temperature_bias_trim.")

    @classmethod
    def on_session_abort(
        cls,
        session: CalibrationSession,
        executor=None,
    ) -> None:
        data = session.data if isinstance(session.data, dict) else {}
        _stop_bias_trim_jobs(data)
