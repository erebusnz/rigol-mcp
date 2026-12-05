import sys
from importlib.metadata import requires

import pytest
from packaging.requirements import Requirement


def usb_requirements(environment=None):
    return [
        req for req in map(Requirement, requires("rigol-mcp"))
        if req.name == "libusb-package" and (req.marker is None or req.marker.evaluate(environment))
    ]


@pytest.mark.parametrize(("python", "system", "machine", "bundled"), [
    ("3.13", "linux", "aarch64", True),
    ("3.14", "win32", "AMD64", True),
    ("3.14", "win32", "x86_64", True),
    ("3.14", "win32", "x86", True),
    ("3.14", "win32", "ARM64", False),
    ("3.14", "darwin", "x86_64", True),
    ("3.14", "darwin", "arm64", True),
    ("3.14", "linux", "x86_64", False),
    ("3.14", "linux", "aarch64", False),
    ("3.14", "linux", "armv7l", False),
    ("3.14", "freebsd14", "amd64", False),
    ("3.15", "win32", "AMD64", True),
])
def test_usb_helper_requirement(python, system, machine, bundled):
    environment = {
        "python_version": python,
        "python_full_version": f"{python}.0",
        "sys_platform": system,
        "platform_machine": machine,
    }
    helpers = usb_requirements(environment)
    assert len(helpers) == int(bundled)
    if bundled and python != "3.13":
        assert "1.0.26.3" not in helpers[0].specifier
        assert "1.0.30.1" in helpers[0].specifier


@pytest.mark.skipif(sys.version_info < (3, 14), reason="Checks the Python 3.14+ wheels")
def test_bundled_usb_backend_loads():
    if not usb_requirements():
        pytest.skip("This platform uses system libusb")
    import libusb_package

    assert libusb_package.get_library_path().is_file()
    assert libusb_package.get_libusb1_backend() is not None
