# Export acquisition memory

Use `export_acquisition` to save the full stopped record from a DS1000Z/MSO1000Z or a supported DHO model. It writes one binary file per channel and a JSON manifest on the server computer. [Supported models](hardware-support.md)

## Choose the waveform source

Rigol's waveform reading mode determines which points the scope returns. [Rigol waveform reading modes](https://download.rigol.com/en/Manual/Digital%20Oscilloscope/DHO800/DHO800900_ProgrammingGuide_EN.pdf#page=427)

| Rigol data source | MCP call | What you receive |
|---|---|---|
| **Screen** (`NORM`) | `get_waveform` on one channel | A text analysis of the displayed waveform. Set `return_points=true` for the `times_s` and `voltages_v` arrays. The display read covers up to 1,200 waveform points on DS1000Z or 1,000 on DHO. |
| **Memory** (`RAW`) | `export_acquisition` on a stopped scope | The acquired points for each requested channel, with timing and scaling information. Use these for offline filtering, decoding, or analysis of short events. |

The legacy `raw_data` flag is an alias for `return_points`. An explicit `return_points` takes precedence.

## Capture settings

Use `set_trigger` to choose the edge source, slope and level. With `set_trigger_options` you can set sweep (`AUTO` or `NORM`), holdoff in seconds, and trigger coupling (`AC`, `DC`, `LFR`, or `HFR`). Coupling requires an analog-channel edge trigger. Holdoff depends on the trigger type. Unavailable settings read back as `null`.

Use `set_acquisition` to select normal (`NORM`), peak detect (`PEAK`), or averaging (`AVER`). DS1000Z and MHO900/MHO98 also support high resolution (`HRES`). The average count is a power of two, up to 1,024 on DS1000Z or 65,536 on DHO and MHO900/MHO98. Memory depth accepts `AUTO` or a point count such as `10k` or `1M`. Available depths depend on the model, enabled channels, timebase, and acquisition type. Check `memory_depth_verification` in the result. Some scopes report a point count in automatic mode, so verification of `AUTO` can be `unavailable`.

On a running scope, `wait_for_trigger` returns `triggered: true` when it observes `TD` and `triggered: false` on timeout. The status is `null` if the timeout expires before the first reading. If the scope reports `STOP`, `triggered` is `null`. For a single capture, check for `STOP` with `get_acquisition_info` before exporting.

## Single-shot capture

Use `arm_single` (alias `single`) when you want control back to generate the event yourself. To wait for the event and read it in one call, use `arm_and_get_waveforms` with the enabled analog channels you want to inspect. For example, these arguments trigger on CH2 and return the usual `get_waveform` text for CH1 and CH2, in that order.

```json
{"channels": ["CHAN1", "CHAN2"], "trigger": {"source": "CHAN2", "slope": "NEG", "level": 1.5}, "timeout_s": 10}
```

Omit `trigger` to use the current setup. Explicit edge settings persist. Each result includes the trigger mode read back before arming. For an edge trigger it also includes the source, slope, and level. The wait defaults to 5 seconds and accepts positive values up to 120 seconds.

On timeout, the tool returns the trigger setup and last observed status without waveform data. `WAIT (armed)` means the scope can still capture a later event. `STOP (also reported before arming)` means the scope already showed `STOP` and the call timed out before it could verify a new stopped record.

A stopped acquisition stays available for inspection or export. **Trigger observed** means the tool saw `TD` and then `STOP` for this shot. **TD status not observed** means polling saw `STOP` without identifying a `TD` for this shot. A fast trigger and a manual stop can both produce this result.

## Capture and export

1. Enable the channels you want and set the timebase and trigger before acquiring. Use `arm_single` for a triggered capture, or `stop` to freeze the current acquisition.
2. Call `get_acquisition_info`. Check for `STOP`, the enabled channels, and `acquisition_memory` in `supported_transfer_modes`. After `arm_single`, allow the trigger event to occur. A manually stopped record also reports `STOP`.
3. Call `export_acquisition` with `{}` for all enabled analog channels, or select channels as in the example below. Leave the front panel and other SCPI clients idle until it returns.
4. Check `complete`, `manifest_current`, and `warnings` in the result. Open the returned `manifest_path`. If you use a remote server, copy the entire acquisition directory, including its binary files, to your analysis computer.

```json
{"channels": ["CHAN1", "CHAN2"]}
```

Each export creates a unique subdirectory under `waveforms/` in the server's working directory. Set `RIGOL_WAVEFORM_DIR` to choose another parent directory, or supply `output_dir` for a single call. Requested channels must already be enabled.

## Read the files

`manifest.json` records the instrument settings, units, sample counts, and a waveform preamble for each channel. The `file` field names the corresponding binary file, for example `CHAN1.bin`.

| Family | Transfer format | Manifest `dtype` |
|---|---|---|
| DS1000Z / MSO1000Z | One unsigned byte per point | `uint8` |
| Supported DHO models | One little-endian unsigned 16-bit word per point | `<u2` |

The [Python reader](../examples/read_acquisition.py) converts the codes to time and channel values using NumPy. From the checkout, replace the path with the returned manifest path and select an exported channel. The command prints the first five points. The script's `read_channel` function can also load a complete channel for analysis.

```sh
uv run --with numpy python examples/read_acquisition.py "/path/to/acquisition/manifest.json" CHAN1
```

For zero-based index `i`, the trigger-relative time in seconds is `xorigin + (i - xreference) * xincrement`. The channel value is `(code - yorigin - yreference) * yincrement`, evaluated with a signed or floating-point value for `code`. The preamble includes the probe factor. Read the unit from the channel settings. When `timestamps_aligned` is false, use each channel's own time axis.

The recorded length comes from the waveform metadata. The memory-depth setting can be `AUTO`. The export timestamps describe the file transfer. The scope does not provide the acquisition timestamp through this tool.

## Incomplete exports

If `complete` is false, inspect `error` and `warnings` before using any files. A partial channel's `points` and `exported_range` describe the validated prefix. A file interrupted during writing can contain extra bytes after that prefix.

If `manifest_current` is false, retain the tool response. Its `recovery_manifest` contains the available scaling metadata and validated counts, and `persisted_points` reports the last counts written to the on-disk manifest. If `transfer_settings_restored` is false, check the scope's waveform transfer settings before further reads.
