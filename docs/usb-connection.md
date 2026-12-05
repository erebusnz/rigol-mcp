# Connect over USB

Connect the scope's USB **Device** port to the computer running rigol-mcp with a USB data cable. The server uses USB Test and Measurement Class (USBTMC). The USB host port intended for a flash drive serves a different purpose.

## Configure the server

Add this setting to the file passed to `uvx --env-file`, or to `.env` beside `pyproject.toml` in a checkout.

```dotenv
RIGOL_USB=1
```

A single Rigol USB scope is discovered automatically. If discovery reports more than one scope, set `RIGOL_USB_SERIAL` to the serial of the one you want. To select an instrument directly, paste its full USB VISA address from your VISA test panel into `RIGOL_USB_RESOURCE`. A direct address takes precedence over serial selection and bypasses discovery.

## Windows

The server selects the VISA backend that matches the driver bound to the scope's USB interface.

| USB driver | Server backend | Setup |
|---|---|---|
| Native USB Test and Measurement Device driver | NI-VISA or another IVI VISA runtime (`@ivi`) | Use the driver and VISA runtime supplied with your instrument software, such as Rigol UltraSigma with NI-VISA. |
| WinUSB | PyVISA-py (`@py`) | Bind the scope's USB interface to WinUSB using Zadig. |

On Python 3.14 and later, x86 and x64 Windows installations include libusb for the PyVISA-py backend. On native Windows ARM64, install a compatible libusb for WinUSB or use a VISA runtime with its matching driver.

To install WinUSB, power on the connected scope, open Zadig, and choose **Options → List All Devices**. Select the Rigol scope by its model and verify the Rigol USB vendor ID `1AB1`. Choose **WinUSB** and then **Install Driver** or **Replace Driver**. Changing the driver binding affects which other USB software can use that interface. For UltraSigma access, restore the native USBTMC driver in Device Manager. [Zadig](https://zadig.akeo.ie/)

## Linux

On Python 3.14 and later, PyVISA-py uses the system libusb 1.0 runtime by default. The package is `libusb-1.0-0` on Debian and Raspberry Pi OS, and `libusb` on Alpine. To install a bundled wheel where available, add `--with "libusb-package>=1.0.26.4" --no-build-package libusb-package` before the package name in your `uvx` command.

The PyVISA-py backend needs access to the USB device. On a system using the `plugdev` group, put the following rule in `/etc/udev/rules.d/60-rigol.rules` and make sure your user belongs to that group. On other distributions, use the local group for instrument access.

```text
SUBSYSTEM=="usb", ATTR{idVendor}=="1ab1", MODE="0660", GROUP="plugdev"
```

Reload the rules and reconnect the scope. Log in again if you changed group membership.

```sh
sudo udevadm control --reload-rules
```

If the interface is busy, close other instrument applications and check whether the kernel's `usbtmc` driver has claimed it. The libusb backend needs to claim that interface. [PyVISA-py USB requirements](https://pyvisa.readthedocs.io/projects/pyvisa-py/en/latest/installation.html)

## macOS

Intel and Apple silicon Macs use the bundled libusb backend. If PyVISA reports that the USB backend is unavailable, install the system libusb 1.0 runtime. [PyVISA-py USB requirements](https://pyvisa.readthedocs.io/projects/pyvisa-py/en/latest/installation.html)

## Verify the connection

From an MCP client, call `idn` to check the instrument identity and USB connection. From a checkout, you can also run the [connection example](../examples/check_connection.py).

```sh
uv run python examples/check_connection.py
```

The scope should return its manufacturer, model, serial number, and firmware. If opening the USB connection hangs during VISA device clear, set `RIGOL_USB_SKIP_CLEAR=1` in `.env` and restart the server. In an MCP client, `idn` also reports the selected backend and VISA address.

Continue with [MCP client setup](../README.md#mcp-client-setup). To share a USB scope between clients, run one server beside the instrument. [Remote operation](remote-operation.md)
