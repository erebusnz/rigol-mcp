# Hardware testing

We’re looking for volunteers to test every applicable MCP tool on every compatible Rigol oscilloscope. A pull request with results for even one tool on one scope is welcome. [Contribute a test](#contribute-a-test)

## Test status by model

**Hardware tested** means a contributor ran the listed functions on that model with `rigol-mcp`. Models marked **Pending** are waiting for their first hardware report. **Fork only** means a contributor tested a fork and we’re looking for confirmation with this project. For the operations available on each series, see [supported hardware](../README.md#supported-hardware).

The maintainer uses DS1000Z scopes for hardware regression testing of LAN reads and reconnects, trigger and acquisition controls, and command timing. [LAN reads (PR #11)](https://github.com/erebusnz/rigol-mcp/pull/11#issuecomment-7408099673) · [LAN reconnects (PR #12)](https://github.com/erebusnz/rigol-mcp/pull/12) · [Trigger and acquisition controls (PR #13)](https://github.com/erebusnz/rigol-mcp/pull/13#issuecomment-7404829430) · [Command timing (PR #14)](https://github.com/erebusnz/rigol-mcp/pull/14)

| Rigol series | Model number | Test status | Report |
|---|---|---|---|
| DS1000Z | `DS1054Z` | Hardware tested (USB, WinUSB/pyvisa-py). Identification, displayed waveform, measurements, and screenshots. | [PR #1](https://github.com/erebusnz/rigol-mcp/pull/1#issuecomment-4654467429) by [@erebusnz](https://github.com/erebusnz) |
| DS1000Z | `DS1104Z` | Hardware tested. LAN and USB checks cover identification, four-channel state and full memory export, acquisition information, channel validation, trigger limits, cursor readbacks, and reconnects. | [PR #3](https://github.com/erebusnz/rigol-mcp/pull/3), [PR #4](https://github.com/erebusnz/rigol-mcp/pull/4), [PR #8](https://github.com/erebusnz/rigol-mcp/pull/8), and [LAN use (PR #11)](https://github.com/erebusnz/rigol-mcp/pull/11#issuecomment-7408099673) by [@erebusnz](https://github.com/erebusnz). [Trigger and cursor checks (PR #7)](https://github.com/erebusnz/rigol-mcp/pull/7) |
| DS1000Z | `DS1074Z`, `DS1074Z-S`, `DS1104Z-S` | Pending | — |
| DS1000Z Plus | `DS1074Z Plus`, `DS1074Z-S Plus`, `DS1104Z Plus`, `DS1104Z-S Plus` | Pending | — |
| MSO1000Z | `MSO1074Z`, `MSO1074Z-S`, `MSO1104Z`, `MSO1104Z-S` | Pending | — |
| DHO800 | `DHO804` | Hardware tested (LAN, firmware `00.01.01`). Identification, scope state, acquisition information, measurements, displayed waveform, screenshots, and full memory export. | [Export tests (PR #10)](https://github.com/erebusnz/rigol-mcp/pull/10) and [remote setup (PR #7)](https://github.com/erebusnz/rigol-mcp/pull/7) by [@4pplet](https://github.com/4pplet) |
| DHO800 | `DHO814` | Fork only (LAN, firmware `00.01.05`). Measurements, cursors, and RAW waveform transfers. | [Fork test report](https://github.com/gloveboxes/rigol-mcp/blob/ffce0bc501ddffcf2f99132c0fb19ebf68bd9dc4/docs/reports/dho814_advanced_mcp_acceptance_report.json) and [article](https://techcommunity.microsoft.com/blog/educatordeveloperblog/connecting-github-copilot-to-my-oscilloscope/4555545) by [@gloveboxes](https://github.com/gloveboxes) |
| DHO800 | `DHO802`, `DHO812`, `DHO824` | Pending | — |
| DHO900 | `DHO924S` | Hardware tested (LAN, firmware `00.01.05`). Acquisition controls, channel, timebase and trigger settings, measurements, cursors, and screenshots. | [PR #1](https://github.com/erebusnz/rigol-mcp/pull/1#issuecomment-4650396253) by [@irudoy](https://github.com/irudoy) |
| DHO900 | `DHO914`, `DHO914S`, `DHO924` | Pending | — |
| DHO1000 | `DHO1072`, `DHO1074`, `DHO1102`, `DHO1104`, `DHO1202`, `DHO1204` | Pending | — |
| DHO1000U | `DHO1202U`, `DHO1204U` | Pending | — |
| DHO4000 | `DHO4204`, `DHO4404`, `DHO4804` | Pending | — |
| DS2000A | `DS2202A` | Hardware tested (USB, NI-VISA). Identification and reconnect. | [PR #5](https://github.com/erebusnz/rigol-mcp/pull/5) by [@Arkaqius](https://github.com/Arkaqius) |
| DS2000A | `DS2072A`, `DS2072A-S`, `DS2102A`, `DS2102A-S`, `DS2202A-S`, `DS2302A`, `DS2302A-S` | Pending | — |
| MSO2000A | `MSO2072A`, `MSO2072A-S`, `MSO2102A`, `MSO2102A-S`, `MSO2202A`, `MSO2202A-S`, `MSO2302A`, `MSO2302A-S` | Pending | — |
| MHO900 / MHO98 | `MHO934`, `MHO954`, `MHO984`, `MHO98` | Pending | — |
| MHO2000 | `MHO2024`, `MHO2034` | Pending | — |
| DHO5000 | `DHO5054`, `DHO5058`, `DHO5104`, `DHO5108` | Pending | — |
| MHO5000 | `MHO5054`, `MHO5056`, `MHO5104`, `MHO5106` | Pending | — |
| DS9000 | `DS9202`, `DS9204`, `DS9404`, `DS9604` | Pending | — |
| MSO9000 | `MSO9402` | Pending | — |

## Contribute a test

1. Find your model above and choose an [MCP tool to test](../README.md#tools). For a model with identification support only, start with `idn` and compare the reported channel count with the scope. If your model is missing, see [adding a model](hardware-support.md#adding-a-model).
2. Record the model and firmware from `idn`, your `rigol-mcp` version or commit, and whether you used LAN or USB. Include the tool call, what you expected, and what happened. For example, compare the frequency returned by `measure` with the scope’s front-panel reading for the same channel.
3. Give your model its own row listing the functions you tested. In **Report**, link to the results and credit the tester with a GitHub profile link. The pull request itself can serve as the report. [Open a pull request](https://github.com/erebusnz/rigol-mcp/compare)

Failed checks help identify gaps too. We welcome PRs with test results, automated tests, or driver changes that extend coverage.
