#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.13"
# dependencies = [
#     "curl-cffi>=0.17.0,<0.18.0",
#     "pyelftools>=0.33",
#     "pydantic>=2.14.3",
#     "pydtcpip>=1.0.0,<2.0.0",
#     "rich>=15.0.0",
#     "typer>=0.29.1",
#     "unicorn>=2.1.4",
# ]
# ///
"""
Obtain and validate DTCP-IP device credentials using a supported DiNAS application.
Run with: uv run https://share.markund.f5.si/dtcp-keyRegister.py
LICENSE: CC0-1.0
"""

import base64
import hashlib
import io
import os
import re
import ssl
import struct
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zipfile import BadZipFile, ZipFile

import typer
from curl_cffi import requests
from curl_cffi.requests.exceptions import RequestException
from elftools.elf.elffile import ELFFile
from elftools.elf.relocation import RelocationSection
from elftools.elf.sections import SymbolTableSection
from pydantic import ValidationError
from pydtcpip.dtcp.crypto import DeviceCredentials
from pydtcpip.errors import PyDTCPIPError
from rich.console import Console
from rich.panel import Panel
from unicorn import UC_ARCH_ARM64, UC_HOOK_CODE, UC_MODE_ARM
from unicorn.arm64_const import (
    UC_ARM64_REG_LR,
    UC_ARM64_REG_PC,
    UC_ARM64_REG_SP,
    UC_ARM64_REG_TPIDR_EL0,
    UC_ARM64_REG_X0,
    UC_ARM64_REG_X1,
    UC_ARM64_REG_X2,
    UC_ARM64_REG_X3,
)
from unicorn.unicorn import Uc, UcError


@dataclass(frozen=True)
class Application:
    sha256: str
    download_url: str
    endpoint: str
    resources: tuple[str, str, str]
    identity_offset: int
    identity_length: int
    password_start: int
    password_end: int
    locate_base: int
    decrypt: int
    decrypt_callback: int
    base_apk: str | None
    device_id_mask: bytes
    device_id_suffix: bytes = b"TrG$>q"
    native_library: str = "libdixim_secureplayer_native.so"
    requires_legacy_tls: bool = False
    password_stack_offset: int = 0x10
    password_buffer_register: int | None = None
    module_base_storage: int | None = None


APPLICATIONS = {
    "regza": Application(
        sha256="efc97741bbca5020cc6ff4b3f03b4f0a4397ab2d01adea6697aa8dc2752a54f0",
        download_url="https://share.markund.f5.si/Regza_v1.2.7.apk",
        endpoint="https://s6qwu9dv.digion.com/ActivationServer/service",
        resources=("res/03.dat", "res/B5.dat", "res/KY.dat"),
        identity_offset=0x48EE7,
        identity_length=34,
        password_start=0xCB0B8,
        password_end=0xCB658,
        locate_base=0x1227C4,
        decrypt=0x11D5A0,
        decrypt_callback=0x127794,
        base_apk=None,
        device_id_mask=bytes.fromhex(
            "13673527f048b01e9f78730987d4ec6763e7d5348eed431d38713fcb86e5fb58"
        ),
        requires_legacy_tls=True,
    ),
    "cableplus": Application(
        sha256="c6dfaef253629f7d4952a5ebc6e113bcd3b14667aa323c6a9351d160c0f99ba6",
        download_url="https://share.markund.f5.si/CablePlusRemote_v3.28.0.apk",
        endpoint="https://s6qwu9dv.digion.com/ActivationServer/service",
        resources=("res/03.dat", "res/B5.dat", "res/KY.dat"),
        identity_offset=0x5C2F1,
        identity_length=12,
        password_start=0xCAD64,
        password_end=0xCB300,
        locate_base=0xE65D8,
        decrypt=0xE13C4,
        decrypt_callback=0xEB5A8,
        base_apk=None,
        device_id_mask=bytes.fromhex(
            "5d15c31151ea8b3dcea43bd08e1254bfba932ec70f86debb2e391d50211299a8"
        ),
        device_id_suffix=b"Ie$qEo",
        requires_legacy_tls=True,
    ),
    "catv": Application(
        sha256="297ea03986a68cca51c6eec79e92b37ded9c1429b5cbd38141189380c0b6d223",
        download_url="https://share.markund.f5.si/DiXiM_v5.6.4.apk",
        endpoint="https://s6qwu9dv.digion.com/ActivationServer/service",
        resources=("res/03.dat", "res/B5.dat", "res/KY.dat"),
        identity_offset=0x59409,
        identity_length=3,
        password_start=0xB9280,
        password_end=0xB9818,
        locate_base=0xE0B8C,
        decrypt=0xDB968,
        decrypt_callback=0xE5B5C,
        base_apk=None,
        device_id_mask=bytes.fromhex(
            "fa909eba2b10fe470832d0cdddbb7432469bf159a71ce4162b51ddf40a9c4478"
        ),
        requires_legacy_tls=True,
    ),
}


def read_application(
    apk: bytes, application: Application
) -> tuple[bytes, bytes, bytes, bytes, bytes, str]:
    """
    Read the authentication material and ARM64 library from a supported APK.

    Args:
        apk (bytes): Complete APK or XAPK archive
        application (Application): Expected archive hash and native entry points

    Returns:
        tuple[bytes, bytes, bytes, bytes, bytes, str]: CA, certificate, private key,
            key password, DTCP library, and product identifier
    """

    if hashlib.sha256(apk).hexdigest() != application.sha256:
        raise ValueError("The APK does not match the selected method.")
    with ZipFile(io.BytesIO(apk)) as archive:
        # Split XAPK distributions contain a base APK and an ARM64 configuration APK
        if application.base_apk is not None:
            base = archive.read(application.base_apk)
            arm64 = archive.read("config.arm64_v8a.apk")
        else:
            base = apk
            arm64 = apk
    with ZipFile(io.BytesIO(base)) as archive:
        # Recover the repeating eight-byte XOR mask from the known PEM prefix
        pem_files = []
        for name in application.resources:
            encrypted = archive.read(name)
            mask = bytes(
                left ^ right
                for left, right in zip(encrypted[:8], b"Bag Attr", strict=True)
            )
            pem_files.append(
                bytes(
                    value ^ mask[index % len(mask)]
                    for index, value in enumerate(encrypted)
                )
            )
    with ZipFile(io.BytesIO(arm64)) as archive:
        helper = archive.read("lib/arm64-v8a/libdixim_activation_helper_jni.so")
        library = archive.read(f"lib/arm64-v8a/{application.native_library}")
    identity = helper[
        application.identity_offset : application.identity_offset
        + application.identity_length
    ].decode("ascii")

    # Execute the helper's original instructions to construct the TLS key password
    machine = Uc(UC_ARCH_ARM64, UC_MODE_ARM)
    machine.mem_map(0, 0x400000)
    machine.mem_map(0x10000000, 0x200000)
    elf = ELFFile(io.BytesIO(helper))
    for segment in elf.iter_segments():
        if segment["p_type"] == "PT_LOAD":
            machine.mem_write(segment["p_vaddr"], segment.data())
    machine.reg_write(UC_ARM64_REG_SP, 0x10100000)
    password_address = 0x10100000 + application.password_stack_offset
    # Older versions keep the output buffer address in a register at this entry point
    if application.password_buffer_register is not None:
        machine.reg_write(application.password_buffer_register, password_address)
    machine.emu_start(
        application.password_start, application.password_end, count=100000
    )
    if machine.reg_read(UC_ARM64_REG_PC) != application.password_end:
        raise RuntimeError("Failed to prepare the client certificate.")
    password = bytes(machine.mem_read(password_address, 128)).split(b"\0", 1)[0]
    return pem_files[0], pem_files[1], pem_files[2], password, library, identity


def create_device_id(application: Application, android_id: str) -> str:
    """
    Derive the activation device identifier using the original application's algorithm.

    Args:
        application (Application): Application-specific mask and suffix
        android_id (str): Hexadecimal representation of a 64-bit Android ID

    Returns:
        str: The 64-character hexadecimal id1 field for the activation request
    """

    if re.fullmatch(r"[0-9a-fA-F]{1,16}", android_id) is None:
        raise ValueError("Android ID must contain 1 to 16 hexadecimal digits.")

    # Java encodes each 32-bit half as six ASCII characters, starting at the lowest bits
    value = int(android_id, 16)
    hardware_id = bytearray()
    for word in (value >> 32, value & 0xFFFFFFFF):
        for shift in range(0, 32, 6):
            hardware_id.append(((word >> shift) & 0x3F) + 0x20)

    # Hash the twelve characters with the application-specific six-byte suffix
    # XOR the digest with the application mask and encode it as lowercase hexadecimal
    digest = hashlib.sha256(hardware_id + application.device_id_suffix).digest()
    return bytes(
        value ^ mask
        for value, mask in zip(digest, application.device_id_mask, strict=True)
    ).hex()


def request_key(
    application: Application,
    ca: bytes,
    cert: bytes,
    key: bytes,
    password: bytes,
    identity: str,
    device_id: str,
) -> bytes:
    """
    Request the encrypted device credentials from the activation API.

    Args:
        application (Application): Application version and activation endpoint
        ca (bytes): Server verification CA bundled with the APK
        cert (bytes): Client certificate bundled with the APK
        key (bytes): Encrypted client private key bundled with the APK
        password (bytes): Client private key password
        identity (str): Application product identifier
        device_id (str): Activation identifier derived from the Android ID

    Returns:
        bytes: Encrypted device credential payload
    """

    context = ssl.create_default_context(cadata=ca.decode("ascii"))
    # Match the application's TLS verification using its bundled CA without hostname checks
    context.check_hostname = False
    context.verify_flags &= ~ssl.VERIFY_X509_STRICT
    # Enable legacy TLS compatibility only for applications that require older signatures
    if application.requires_legacy_tls is True:
        context.set_ciphers("DEFAULT:@SECLEVEL=0")
    with TemporaryDirectory(prefix="dinas-minter-") as directory:
        cert_path, key_path = Path(directory) / "cert.pem", Path(directory) / "key.pem"
        cert_path.write_bytes(cert)
        key_path.write_bytes(key)
        context.load_cert_chain(cert_path, key_path, password=password)

    body = urlencode({"id1": device_id, "id2": identity}).encode("ascii")
    request = Request(
        application.endpoint,
        data=body,
        headers={
            "User-Agent": "actc/1.0",
            "Content-Type": "application/x-www-form-urlencoded",
        },
    )
    with urlopen(request, context=context, timeout=30) as response:
        data = base64.b64decode(response.read(), validate=True)
    if (
        len(data) != 292
        or int.from_bytes(data[8:12], "big") not in (1, 3)
        or int.from_bytes(data[16:20], "big") != 240
    ):
        raise ValueError(
            "The activation server returned an unexpected response format."
        )
    return data[20:260]


class DigiOnMachine:
    """Decrypt the activation payload with the APK's original ARM64 library."""

    def __init__(self, library: bytes, application: Application) -> None:
        """
        Load the library and provide the runtime functions needed for decryption.

        Args:
            library (bytes): ARM64 ELF library from the validated APK
            application (Application): Native entry points for this APK version
        """

        self.application = application
        self.base = 0x1000000
        self.heap = 0x10010000
        self.imports: dict[int, str] = {}
        self.machine = Uc(UC_ARCH_ARM64, UC_MODE_ARM)
        self.machine.mem_map(self.base, 0x600000)
        self.machine.mem_map(0x500000, 0x100000)
        self.machine.mem_map(0x10000000, 0x2000000)
        elf = ELFFile(io.BytesIO(library))
        symbols = elf.get_section_by_name(".dynsym")
        if not isinstance(symbols, SymbolTableSection):
            raise ValueError(
                "The application library is missing required symbol information."
            )
        for segment in elf.iter_segments():
            if segment["p_type"] == "PT_LOAD":
                self.machine.mem_write(self.base + segment["p_vaddr"], segment.data())
        for section in elf.iter_sections():
            if not isinstance(section, RelocationSection) or section.is_RELA() is False:
                continue
            for relocation in section.iter_relocations():
                kind = relocation["r_info_type"]
                if kind == 1027:
                    value = self.base + relocation["r_addend"]
                elif kind in (1025, 1026, 257):
                    symbol = symbols.get_symbol(relocation["r_info_sym"])
                    value = symbol["st_value"]
                    if value == 0:
                        value = 0x500000 + relocation["r_info_sym"] * 16
                        self.imports[value] = symbol.name
                    else:
                        value += self.base
                else:
                    raise ValueError(f"Unsupported ARM64 relocation: {kind}")
                self.machine.mem_write(
                    self.base + relocation["r_offset"], struct.pack("<Q", value)
                )
        self.machine.reg_write(UC_ARM64_REG_SP, 0x11F00000)
        self.machine.reg_write(UC_ARM64_REG_TPIDR_EL0, 0x11F10000)
        self.machine.hook_add(
            UC_HOOK_CODE, self._handle_import, begin=0x500000, end=0x510000
        )
        self.machine.hook_add(
            UC_HOOK_CODE,
            self._module_base,
            begin=self.base + application.locate_base,
            end=self.base + application.locate_base,
        )

    def _module_base(self, machine: Uc, address: int, size: int, data: object) -> None:
        """
        Supply the library base address to the native runtime.

        Args:
            machine (Uc): Emulator invoking this hook
            address (int): Address of the intercepted instruction
            size (int): Size of the intercepted instruction
            data (object): User data supplied by Unicorn
        """

        # Return the mapped address instead of inspecting Android's /proc/self/maps
        # Older versions also store the address in a big-endian library variable
        if self.application.module_base_storage is not None:
            machine.mem_write(
                self.base + self.application.module_base_storage,
                struct.pack(">Q", self.base),
            )
        machine.reg_write(UC_ARM64_REG_X0, self.base)
        machine.reg_write(UC_ARM64_REG_PC, machine.reg_read(UC_ARM64_REG_LR))

    def _handle_import(
        self, machine: Uc, address: int, size: int, data: object
    ) -> None:
        """
        Implement the external functions used by the native decryption routine.

        Args:
            machine (Uc): Emulator invoking this hook
            address (int): Address assigned to the imported function
            size (int): Size of the intercepted instruction
            data (object): User data supplied by Unicorn
        """

        name = self.imports[address]
        args = [
            machine.reg_read(reg)
            for reg in (
                UC_ARM64_REG_X0,
                UC_ARM64_REG_X1,
                UC_ARM64_REG_X2,
                UC_ARM64_REG_X3,
            )
        ]
        result = 0
        if name in ("malloc", "calloc"):
            length = args[0] * (args[1] if name == "calloc" else 1)
            result = self.heap
            self.heap += (length + 15) & ~15
        elif name in ("memcpy", "__memcpy_chk", "memmove"):
            machine.mem_write(args[0], bytes(machine.mem_read(args[1], args[2])))
            result = args[0]
        elif name in ("memset", "__memset_chk"):
            machine.mem_write(args[0], bytes([args[1] & 255]) * args[2])
            result = args[0]
        elif name == "memcmp":
            left, right = (
                bytes(machine.mem_read(args[0], args[2])),
                bytes(machine.mem_read(args[1], args[2])),
            )
            result = int(left > right) - int(left < right)
        elif name == "strcmp":
            left = bytes(machine.mem_read(args[0], 4096)).split(b"\0", 1)[0]
            right = bytes(machine.mem_read(args[1], 4096)).split(b"\0", 1)[0]
            result = int(left > right) - int(left < right)
        elif name == "strlen":
            result = bytes(machine.mem_read(args[0], 4096)).index(0)
        elif name == "sysconf":
            result = 4096
        elif name not in (
            "free",
            "pthread_mutex_lock",
            "pthread_mutex_unlock",
            "mprotect",
            "__clear_cache",
        ):
            raise RuntimeError(f"Unsupported ARM64 external function: {name}")
        machine.reg_write(UC_ARM64_REG_X0, result & ((1 << 64) - 1))
        machine.reg_write(UC_ARM64_REG_PC, machine.reg_read(UC_ARM64_REG_LR))

    def recover(self, data: bytes) -> DeviceCredentials:
        """
        Decrypt the payload and verify the certificate signature and matching private key.

        Args:
            data (bytes): Encrypted payload returned by the activation API

        Returns:
            DeviceCredentials: Validated device credentials
        """

        self.machine.mem_write(0x11001000, data)
        for register, value in zip(
            (UC_ARM64_REG_X0, UC_ARM64_REG_X1, UC_ARM64_REG_X2, UC_ARM64_REG_X3),
            (
                0x11001000,
                len(data),
                0x11002000,
                self.base + self.application.decrypt_callback,
            ),
            strict=True,
        ):
            self.machine.reg_write(register, value)
        self.machine.reg_write(UC_ARM64_REG_LR, 0x11FF0000)
        self.machine.emu_start(
            self.base + self.application.decrypt, 0x11FF0000, count=100000000
        )
        if (
            self.machine.reg_read(UC_ARM64_REG_PC) != 0x11FF0000
            or self.machine.reg_read(UC_ARM64_REG_X0) != 1
        ):
            raise RuntimeError("Failed to decrypt the activation payload.")
        decoded = bytes(self.machine.mem_read(0x11002000, len(data)))
        if (
            len(decoded) < 156
            or struct.unpack_from(">II", decoded, 0) != (1, 32)
            or struct.unpack_from(">II", decoded, 40) != (2, 128)
        ):
            raise ValueError("The decrypted data has an unexpected format.")
        return DeviceCredentials(
            certificate=decoded[48:136], private_key=decoded[136:156]
        )


app = typer.Typer(
    help="Obtain DTCP-IP device credentials from the application's activation service.",
    add_completion=False,
)
console = Console(stderr=True)


def download_application(url: str) -> bytes:
    """
    Download the supported application archive.

    Args:
        url (str): Version-specific APK or XAPK download URL

    Returns:
        bytes: Complete application archive
    """

    response = requests.get(url, impersonate="chrome", timeout=120)
    response.raise_for_status()
    return response.content


def issue_credentials(
    method: str, apk: Path | None, android_id: str | None = None
) -> DeviceCredentials:
    """
    Obtain validated device credentials for the selected application.

    Args:
        method (str): Application key in APPLICATIONS
        apk (Path | None): Local APK archive (download the supported version when omitted)
        android_id (str | None): Explicit Android ID (reuse the saved ID when omitted)

    Returns:
        DeviceCredentials: Validated device credentials
    """

    definition = APPLICATIONS[method]
    # Preserve the existing per-application identity across runs and the script migration
    if android_id is None:
        config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
        identity_path = config_home / "dtcp-mint" / f"{method}.android-id"
        if identity_path.exists():
            android_id = identity_path.read_text(encoding="ascii").strip()
        else:
            android_id = os.urandom(8).hex()
            identity_path.parent.mkdir(parents=True, exist_ok=True)
            descriptor = os.open(
                identity_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
            )
            with os.fdopen(descriptor, "w", encoding="ascii") as file:
                file.write(f"{android_id}\n")
    device_id = create_device_id(definition, android_id)

    with console.status("Loading the application APK..."):
        application = (
            apk.read_bytes()
            if apk is not None
            else download_application(definition.download_url)
        )
        ca, cert, private_key, password, library, identity = read_application(
            application, definition
        )
    console.print("[green]✓[/green] Verified the application version and contents")
    with console.status(
        "Requesting initial authentication from the activation service..."
    ):
        key = request_key(
            definition, ca, cert, private_key, password, identity, device_id
        )
    console.print("[green]✓[/green] Retrieved data from the activation service")
    with console.status(
        "Recovering and validating the device certificate and private key..."
    ):
        credentials = DigiOnMachine(library, definition).recover(key)
    console.print(
        "[green]✓[/green] Verified the device certificate signature and matching private key"
    )
    return credentials


def validate_method(value: str) -> str:
    """
    Validate the application name supplied on the command line.

    Args:
        value (str): Requested application name

    Returns:
        str: Validated key in APPLICATIONS
    """

    if value not in APPLICATIONS:
        raise typer.BadParameter(
            f"Choose a supported application: {', '.join(APPLICATIONS)}"
        )
    return value


@app.command(help="Obtain device credentials and save them to a file for pydtcpip.")
def mint(
    method: Annotated[
        str,
        typer.Option(
            "--method",
            callback=validate_method,
            metavar="[" + "|".join(APPLICATIONS) + "]",
            help="Application used to obtain credentials",
        ),
    ] = "regza",
    output: Annotated[
        Path,
        typer.Option(
            "--output", "-o", help="Destination for credentials (.env format)"
        ),
    ] = Path("credentials.env"),
    apk: Annotated[
        Path | None,
        typer.Option(
            "--apk", help="Path to a downloaded APK (download automatically if omitted)"
        ),
    ] = None,
    android_id: Annotated[
        str | None,
        typer.Option(
            "--android-id",
            help="Hexadecimal Android ID (generate and save one per method if omitted)",
        ),
    ] = None,
) -> None:
    if output.exists():
        console.print(f"[red]The destination already exists: {output}[/red]")
        raise typer.Exit(1)
    if output.parent.is_dir() is False:
        console.print(
            f"[red]The destination directory does not exist: {output.parent}[/red]"
        )
        raise typer.Exit(1)

    console.print(
        Panel.fit(
            "Obtaining DTCP-IP device credentials",
            title="DiNAS Minter",
            border_style="cyan",
        )
    )
    try:
        credentials = issue_credentials(method, apk, android_id)
        # Create an owner-readable file exclusively so an existing output is never overwritten
        descriptor = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            file.write(f"PYDTCPIP_CERTIFICATE={credentials.certificate.hex()}\n")
            file.write(f"PYDTCPIP_PRIVATE_KEY={credentials.private_key.hex()}\n")
    except (ValidationError, PyDTCPIPError) as ex:
        # Validation errors may contain private input values, so omit their details
        console.print("[red]Device certificate or private key validation failed.[/red]")
        raise typer.Exit(1) from ex
    except (
        OSError,
        ValueError,
        RuntimeError,
        KeyError,
        BadZipFile,
        UcError,
        RequestException,
    ) as ex:
        console.print(f"[red]Failed to obtain credentials: {ex}[/red]")
        raise typer.Exit(1) from ex
    console.print(
        Panel.fit(f"[green]Saved credentials[/green]\n{output}", border_style="green")
    )
    console.print(f"Pass [bold]{output}[/bold] to pydtcpip's --credentials option.")


if __name__ == "__main__":
    app()
