# Pioreactor Precision Temperature Plugin

Installable Pioreactor plugin providing FIR-based liquid temperature estimation and thermostat automation using:

- MLX90632 object temperature
- MLX90632 ambient temperature
- heating PCB temperature

It also includes a one-point bias-trim calibration flow and seeds a default estimator YAML on install.

## Install from source

```bash
pio plugins install pioreactor_precision_temperature_plugin --source /path/to/pioreactor-precision-temperature-plugin
```

## Post-install behavior

The plugin `post_install.sh` script will:

1. Copy `fir_temperature_estimator_linear_mlx_ambient_pcb_v1.yaml` into:
   `$DOT_PIOREACTOR/storage/estimators/temperature_fir/`
2. Activate it if no FIR estimator is active. Upgrading keeps the selected estimator and its bias trim.

If `DOT_PIOREACTOR` is not set, it defaults to `$HOME/.pioreactor`.

## Volume-dependent temperature response

Starting in 0.2.16, the FIR filter reads the experiment's current volume once per
sample. Its time constant is `tau_s × current_volume_ml / volume_ref_ml`. The
default remains 90 seconds at 25 mL. At zero volume it uses the reference time
constant. Changing volume preserves the previous estimate.

Existing estimator files use the same rule. The additive `k_vol` correction and
`user_bias_c` still apply separately. Check that the recorded volume matches the
actual volume. This change was evaluated offline on constant-volume recordings
at 15, 22, 25 and 30 mL. Results varied by unit, and changing volumes have only
been tested in software.

The one-point trim wizard runs its jobs in a separate test experiment. It reads
`current_volume_ml` from that experiment, falling back to `[bioreactor]` →
`initial_volume_ml` when no volume is stored. Editing the assigned experiment's
volume leaves the test experiment's volume unchanged.

For example, with the default estimator, a trim at a recorded 15 mL uses a
54-second filter time constant. An assigned experiment at 22.5 mL uses 81 seconds.
The estimate can therefore respond faster during trim even with the same vial.
These times describe the filter response. The two-minute stability check stays
the same.

## Configuration defaults

```ini
[temperature_automation.thermostat]
Kp=0.025
Ki=0.0
Kd=13.0
```

## Vendored dependency

This plugin vendors Adafruit's `adafruit_mlx90632.py` source from:
<https://github.com/adafruit/Adafruit_CircuitPython_MLX90632>

License text is included at:
`pioreactor_precision_temperature_plugin/THIRD_PARTY_LICENSE_ADAFRUIT_MLX90632.txt`

## One-point temperature trim

Use the usual vial, liquid volume, stir bar, and external temperature probe.
Enter the target temperature and continue. Heating and stirring start, and the
waiting page advances automatically when the estimate is stable. Abort remains
available throughout the wait. Keep this page open while it checks progress.

The estimate must remain within ±0.15°C of the target for two continuous minutes,
checked approximately every five seconds.
Leaving the band resets the timer; slope and total variation within the band do
not affect acceptance.

Duplicate or stale readings cannot establish stability. Missing readings or gaps
longer than 15 seconds restart the window. The wait fails after 90 minutes and
requests shutdown of the jobs started by this session.

Once stable, heating and stirring continue while you enter the settled external
probe reading. Continue checks the current sensor reading, saves a new estimator,
and stops the session's jobs. Submission never returns to the waiting page.
If the current reading is stale or outside the target range, the form keeps your
input and explains why the trim cannot be saved. Repeated trims add
the measured correction to the existing estimator bias.

This flow requires the core and frontend changes that add `steps.wait()`; update
both alongside the plugin. Stability thresholds are initial engineering defaults,
informed by recent cluster temperature data, and still need physical validation.
