"""Inspect bounded PE import structures for MFG proxy selection (MFG03).

Boundaries: parsing reads executable bytes through a read-only mapping and
returns imported DLL basenames. It performs no writes and accepts only
file-backed RVA ranges within the mapped executable.
"""
from __future__ import annotations
import mmap
import struct
from pathlib import Path

SUPPORTED_NAMES = ('version.dll', 'dinput8.dll', 'winmm.dll', 'd3d9.dll', 'd3d10.dll', 'd3d11.dll', 'd3d12.dll', 'dxgi.dll', 'dsound.dll', 'wininet.dll', 'winhttp.dll', 'xinput1_1.dll', 'xinput1_2.dll', 'xinput1_3.dll', 'xinput1_4.dll', 'xinput9_1_0.dll', 'xinputuap.dll')


def imported_dlls(path: Path) -> frozenset[str]:
    """Return normal and delay-import DLL names as case-folded basenames.

    Raises ``ValueError`` for truncated or malformed structures, unmapped
    import data, and names containing a path. Parsing is bounded to file-backed
    data and does not load or execute the executable.
    """
    with path.open('rb') as source, mmap.mmap(source.fileno(), 0, access=mmap.ACCESS_READ) as data:
        def field(fmt, offset):
            """Read one structure tuple after checking its file bounds."""
            if offset < 0 or offset + struct.calcsize(fmt) > len(data):
                raise ValueError('truncated PE structure')
            return struct.unpack_from(fmt, data, offset)
        if data[:2] != b'MZ':
            raise ValueError('executable is not a PE file')
        pe, = field('<I', 0x3c)
        if data[pe:pe+4] != b'PE\0\0':
            raise ValueError('invalid PE signature')
        sections, = field('<H', pe+6)
        optional_size, = field('<H', pe+20)
        optional = pe+24
        magic, = field('<H', optional)
        if magic not in (0x10b, 0x20b):
            raise ValueError('unsupported PE optional header')
        directory_offset = 112 if magic == 0x20b else 96
        if optional_size < directory_offset:
            raise ValueError('truncated PE optional header')
        image_base, = field('<Q' if magic == 0x20b else '<I', optional+(24 if magic == 0x20b else 28))
        header_size, = field('<I', optional+60)
        count, = field('<I', optional+directory_offset-4)
        mappings = [field('<IIII', optional+optional_size+i*40+8) for i in range(sections)]
        def offset_for(rva, size=1):
            """Translate a bounded RVA only when its bytes exist in the file."""
            if 0 <= rva < header_size and rva+size <= min(header_size, len(data)):
                return rva
            for virtual_size, start, length, raw in mappings:
                if start <= rva and rva+size <= start+length and raw+rva-start+size <= len(data):
                    return raw+rva-start
            raise ValueError('PE import RVA is outside file data')
        names = set()
        for directory, stride in ((1,20), (13,32)):
            if count <= directory or directory_offset+(directory+1)*8 > optional_size:
                continue
            rva, size = field('<II', optional+directory_offset+directory*8)
            if not rva or not size:
                continue
            for i in range(min(size//stride, 65536)):
                values = field('<'+'I'*(stride//4), offset_for(rva+i*stride,stride))
                if not any(values):
                    break
                name_rva = values[3] if directory == 1 else values[1]
                if directory == 13 and not values[0]&1:
                    name_rva -= image_base
                start = offset_for(name_rva)
                end = data.find(b'\0',start,min(start+260,len(data)))
                if end < 0:
                    raise ValueError('unterminated PE import name')
                offset_for(name_rva,end-start+1)
                name = data[start:end].decode('ascii').casefold()
                if '/' in name or '\\' in name:
                    raise ValueError('PE import name contains a path')
                names.add(name)
        return frozenset(names)


def validate_x64_pe(path):
    """Require a Windows AMD64 PE32+ executable for the x64 MFG library.

    Raises ``ValueError`` for non-PE, truncated, wrong-machine, or PE32 input.
    """
    with Path(path).open('rb') as source:
        if source.read(2) != b'MZ':
            raise ValueError('MFG requires a Windows x64 PE executable launched through Wine/Proton')
        source.seek(0x3c)
        pointer = source.read(4)
        if len(pointer) != 4:
            raise ValueError('truncated PE executable')
        source.seek(struct.unpack('<I',pointer)[0])
        header = source.read(26)
        if len(header) != 26 or header[:4] != b'PE\0\0' or struct.unpack_from('<H',header,4)[0] != 0x8664 or struct.unpack_from('<H',header,24)[0] != 0x20b:
            raise ValueError('MFG requires a Windows AMD64 PE32+ executable')
