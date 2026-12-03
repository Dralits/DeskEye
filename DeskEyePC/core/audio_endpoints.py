"""
core/audio_endpoints.py
-----------------------
Renombra los dispositivos de VB-CABLE para que en Discord, Teams, Zoom...
aparezcan como "DeskEye", igual que la cámara:

    Micrófono:  "CABLE Output (VB-Audio Virtual Cable)"  →  "DeskEye (VB-Audio Virtual Cable)"
    Salida:     "CABLE Input (VB-Audio Virtual Cable)"   →  "DeskEye internal (VB-Audio Virtual Cable)"

Es lo mismo que "Configuración → Sonido → Propiedades → Cambiar nombre": se
cambia el nombre del extremo (PKEY_Device_DeviceDesc). La parte entre paréntesis
la pone el driver y se conserva (además deja claro que el cable es de VB-Audio).
Escribir en el almacén de propiedades requiere permisos de administrador.

Se usan las interfaces COM de Windows (MMDevice API) definidas a mano con
comtypes, sin generar código a partir de bibliotecas de tipos (funciona igual
empaquetado con PyInstaller).
"""

import ctypes
import logging
from ctypes import POINTER, byref, c_int, c_ushort, c_void_p, c_wchar_p
from ctypes.wintypes import DWORD, UINT
from typing import List, Tuple

log = logging.getLogger(__name__)

CABLE_INTERFACE_NAME = "VB-Audio Virtual Cable"
MIC_NAME = "DeskEye"
FEED_NAME = "DeskEye internal"

E_RENDER, E_CAPTURE = 0, 1
DEVICE_STATE_ACTIVE = 0x1
DEVICE_STATEMASK_ALL = 0xF
STGM_READ, STGM_READWRITE = 0x0, 0x2
VT_LPWSTR = 31

try:
    import comtypes
    from comtypes import COMMETHOD, GUID, HRESULT, IUnknown
    COMTYPES_AVAILABLE = True
except ImportError:  # pragma: no cover
    COMTYPES_AVAILABLE = False


if COMTYPES_AVAILABLE:
    class PROPERTYKEY(ctypes.Structure):
        _fields_ = [("fmtid", GUID), ("pid", DWORD)]

    class PROPVARIANT(ctypes.Structure):
        # vt + 3 reservados + unión (16 bytes en x64): suficiente para VT_LPWSTR
        _fields_ = [("vt", c_ushort), ("r1", c_ushort), ("r2", c_ushort), ("r3", c_ushort),
                    ("val", c_void_p), ("pad", c_void_p)]

    class IPropertyStore(IUnknown):
        _iid_ = GUID("{886d8eeb-8cf2-4446-8d02-cdba1dbdcf99}")
        _methods_ = [
            COMMETHOD([], HRESULT, "GetCount", (["out"], POINTER(DWORD), "cProps")),
            COMMETHOD([], HRESULT, "GetAt", (["in"], DWORD, "iProp"), (["out"], POINTER(PROPERTYKEY), "pkey")),
            COMMETHOD([], HRESULT, "GetValue", (["in"], POINTER(PROPERTYKEY), "key"),
                      (["out"], POINTER(PROPVARIANT), "pv")),
            COMMETHOD([], HRESULT, "SetValue", (["in"], POINTER(PROPERTYKEY), "key"),
                      (["in"], POINTER(PROPVARIANT), "propvar")),
            COMMETHOD([], HRESULT, "Commit"),
        ]

    class IMMDevice(IUnknown):
        _iid_ = GUID("{D666063F-1587-4E43-81F1-B948E807363F}")
        _methods_ = [
            COMMETHOD([], HRESULT, "Activate", (["in"], POINTER(GUID), "iid"), (["in"], DWORD, "dwClsCtx"),
                      (["in"], c_void_p, "pActivationParams"), (["out"], POINTER(c_void_p), "ppInterface")),
            COMMETHOD([], HRESULT, "OpenPropertyStore", (["in"], DWORD, "stgmAccess"),
                      (["out"], POINTER(POINTER(IPropertyStore)), "ppProperties")),
            COMMETHOD([], HRESULT, "GetId", (["out"], POINTER(c_wchar_p), "ppstrId")),
            COMMETHOD([], HRESULT, "GetState", (["out"], POINTER(DWORD), "pdwState")),
        ]

    class IMMDeviceCollection(IUnknown):
        _iid_ = GUID("{0BD7A1BE-7A1A-44DB-8397-CC5392387B5E}")
        _methods_ = [
            COMMETHOD([], HRESULT, "GetCount", (["out"], POINTER(UINT), "pcDevices")),
            COMMETHOD([], HRESULT, "Item", (["in"], UINT, "nDevice"),
                      (["out"], POINTER(POINTER(IMMDevice)), "ppDevice")),
        ]

    class IMMDeviceEnumerator(IUnknown):
        _iid_ = GUID("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
        _methods_ = [
            COMMETHOD([], HRESULT, "EnumAudioEndpoints", (["in"], c_int, "dataFlow"), (["in"], DWORD, "dwStateMask"),
                      (["out"], POINTER(POINTER(IMMDeviceCollection)), "ppDevices")),
        ]

    CLSID_MMDeviceEnumerator = GUID("{BCDE0395-E52F-467C-8E3D-C4579291692E}")
    _DEVPKEY_FMTID = "{a45c254e-df1c-4efd-8020-67d146a850e0}"
    PKEY_Device_DeviceDesc = PROPERTYKEY(GUID(_DEVPKEY_FMTID), 2)
    PKEY_Device_FriendlyName = PROPERTYKEY(GUID(_DEVPKEY_FMTID), 14)
    PKEY_DeviceInterface_FriendlyName = PROPERTYKEY(GUID("{026e516e-b814-414b-83cd-856d6fef4822}"), 2)


def _read_string(store, key) -> str:
    pv = store.GetValue(byref(key))
    try:
        return ctypes.wstring_at(pv.val) if pv.vt == VT_LPWSTR and pv.val else ""
    finally:
        ctypes.windll.ole32.PropVariantClear(byref(pv))


def _write_string(store, key, value: str):
    buf = ctypes.create_unicode_buffer(value)
    pv = PROPVARIANT()
    pv.vt = VT_LPWSTR
    pv.val = ctypes.cast(buf, c_void_p)
    store.SetValue(byref(key), byref(pv))
    store.Commit()


def _cable_endpoints(state_mask=DEVICE_STATE_ACTIVE):
    """[(flujo, IMMDevice, nombre del extremo, nombre completo)] de los dispositivos de VB-CABLE."""
    enumerator = comtypes.CoCreateInstance(
        CLSID_MMDeviceEnumerator, IMMDeviceEnumerator, comtypes.CLSCTX_ALL
    )
    found = []
    for flow in (E_RENDER, E_CAPTURE):
        collection = enumerator.EnumAudioEndpoints(flow, state_mask)
        for i in range(collection.GetCount()):
            device = collection.Item(i)
            store = device.OpenPropertyStore(STGM_READ)
            if _read_string(store, PKEY_DeviceInterface_FriendlyName) == CABLE_INTERFACE_NAME:
                found.append((flow, device, _read_string(store, PKEY_Device_DeviceDesc),
                              _read_string(store, PKEY_Device_FriendlyName)))
    return found


def list_cable_endpoints() -> List[Tuple[str, str]]:
    """[("render"|"capture", nombre completo)] de VB-CABLE (no requiere administrador)."""
    if not COMTYPES_AVAILABLE:
        return []
    comtypes.CoInitialize()
    try:
        return [("render" if flow == E_RENDER else "capture", full)
                for flow, _dev, _desc, full in _cable_endpoints()]
    finally:
        comtypes.CoUninitialize()


def rename_cable_endpoints() -> int:
    """
    Renombra los extremos de VB-CABLE a "DeskEye". Devuelve el número de extremos
    renombrados (0 si no hay VB-CABLE). Requiere administrador.
    """
    if not COMTYPES_AVAILABLE:
        raise RuntimeError("comtypes is not installed")
    comtypes.CoInitialize()
    try:
        renamed = 0
        for flow, device, desc, full in _cable_endpoints(DEVICE_STATEMASK_ALL):
            new_name = MIC_NAME if flow == E_CAPTURE else FEED_NAME
            if desc == new_name:
                continue
            store = device.OpenPropertyStore(STGM_READWRITE)
            _write_string(store, PKEY_Device_DeviceDesc, new_name)
            log.info("Renamed audio endpoint %r -> %r", full, new_name)
            renamed += 1
        return renamed
    finally:
        comtypes.CoUninitialize()
