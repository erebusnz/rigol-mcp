# Connect over USB

Connect the scope's USB **Device** port to the computer running rigol-mcp with a USB data cable. The server uses USB Test and Measurement Class (USBTMC). The USB host port intended for a flash drive serves a different purpose.

## Configure the server

Create or edit `.env` beside `pyproject.toml` in the checkout.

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

To install WinUSB, power on the connected scope, open Zadig, and choose **Options → List All Devices**. Select the Rigol scope by its model and verify the Rigol USB vendor ID `1AB1`. Choose **WinUSB** and then **Install Driver** or **Replace Driver**. Changing the driver binding affects which other USB software can use that interface. For UltraSigma access, restore the native USBTMC driver in Device Manager. [Zadig](https://zadig.akeo.ie/)

## Linux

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

The project installs PyUSB and, on supported Python versions, a bundled libusb backend. If PyVISA reports that the USB backend is unavailable, install libusb for your system or use the project's default Python 3.13 environment. [PyVISA-py USB requirements](https://pyvisa.readthedocs.io/projects/pyvisa-py/en/latest/installation.html)

## Verify the connection

Run the [connection example](../examples/check_connection.py) from the checkout before starting the MCP client.

```sh
uv run python examples/check_connection.py
```

The scope should return its manufacturer, model, serial number, and firmware. If opening the USB connection hangs during VISA device clear, set `RIGOL_USB_SKIP_CLEAR=1` in `.env` and restart the server. In an MCP client, `idn` also reports the selected backend and VISA address.

Continue with [MCP client setup](../README.md#mcp-client-setup). To share a USB scope between clients, run one server beside the instrument. [Remote operation](remote-operation.md)
