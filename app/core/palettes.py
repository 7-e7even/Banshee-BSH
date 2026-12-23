"""Curated 64-palette table (768 bytes) aligned with Antonio's BSH dark-OLED visual system."""

from __future__ import annotations

from typing import TypedDict


class PaletteEntry(TypedDict):
    """Four-slot palette definition: background, surface, primary and accent RGB hex."""

    id: int
    name: str
    background: str
    surface: str
    primary: str
    accent: str


RAW_PALETTES: tuple[tuple[str, str, str, str, str], ...] = (
    ("BSH Acid Ultraviolet", "#08090C", "#12141A", "#B6F542", "#6C2CF3"),
    ("Solar Copper Wave", "#0B0908", "#171211", "#F27D3B", "#B57EDC"),
    ("Sora Pulse Cyan", "#08090E", "#13151F", "#C04CFD", "#22D3EE"),
    ("Signal Horizon", "#070A0E", "#111720", "#29B6F6", "#5C6BC0"),
    ("Volt Obelisk", "#08090A", "#131517", "#E2FA3E", "#5B21B6"),
    ("Emerald Matrix", "#070A08", "#111714", "#76E05B", "#4F46E5"),
    ("Infrared Cobalt", "#0A080C", "#16121A", "#FF4D6D", "#3B82F6"),
    ("Amber Cathode", "#0B0907", "#181410", "#FFB020", "#7C3AED"),
    ("Arctic Phosphor", "#070B0C", "#10181B", "#2DD4BF", "#818CF8"),
    ("Crimson Synth", "#0C0809", "#1A1114", "#FB7185", "#C026D3"),
    ("Laser Lime Teal", "#070A09", "#101815", "#A3E635", "#06B6D4"),
    ("Obsidian Gold", "#0A0907", "#171510", "#FACC15", "#9333EA"),
    ("Ultraviolet Mint", "#09080D", "#14121E", "#34D399", "#8B5CF6"),
    ("Plasma Tangerine", "#0C0908", "#1A1311", "#FB923C", "#EC4899"),
    ("Cyber Glacier", "#07090D", "#10151E", "#38BDF8", "#A855F7"),
    ("Neon Chartreuse", "#080A07", "#131711", "#BEF264", "#2563EB"),
    ("Nocturne Rose", "#0B080A", "#191217", "#F472B6", "#6366F1"),
    ("Copper Verdigris", "#0A0908", "#161412", "#E07A5F", "#2A9D8F"),
    ("Ion Jade", "#070B09", "#101915", "#4ADE80", "#0EA5E9"),
    ("Electric Flamingo", "#0B080B", "#181118", "#FF5D8F", "#7209B7"),
    ("Sulfur Indigo", "#09090C", "#14141B", "#EAB308", "#4338CA"),
    (" Frost Magenta", "#080A0D", "#12171E", "#67E8F9", "#D946EF"),
    ("Magma Violet", "#0C0807", "#1B1210", "#F97316", "#7E22CE"),
    (" Mint Hyperion", "#070B0A", "#111917", "#5EEAD4", "#6D28D9"),
    ("Cobalt Citron", "#08090D", "#12151F", "#D9F99D", "#1D4ED8"),
    ("Bloodstone Cyan", "#0B0809", "#181113", "#F43F5E", "#0891B2"),
    ("Ochre Nebula", "#0B0A08", "#181612", "#F59E0B", "#6366F1"),
    ("Viper Orchid", "#080B08", "#121812", "#84CC16", "#C084FC"),
    ("Celeste Ruby", "#080A0C", "#12161B", "#7DD3FC", "#E11D48"),
    ("Coral Ultramarine", "#0B0909", "#181314", "#FF7F50", "#3730A3"),
    ("Lime Amethyst", "#090A08", "#141612", "#A3E635", "#9333EA"),
    ("Silver Pulse", "#090A0B", "#141619", "#E2E8F0", "#64748B"),
    ("Titanium Lime", "#090A0A", "#141717", "#C4F82A", "#475569"),
    ("Mercury Violet", "#0A0A0C", "#15151A", "#CBD5E1", "#7C3AED"),
    ("Chrome Ember", "#0B0A09", "#171513", "#FDBA74", "#64748B"),
    ("Graphite Aqua", "#080A0B", "#131719", "#22D3EE", "#475569"),
    ("Abyssal Coral", "#07090B", "#101419", "#FB7185", "#0284C7"),
    ("Dusk Marigold", "#0B0908", "#171411", "#FBBF24", "#BE185D"),
    ("Quantum Pistachio", "#080B09", "#121815", "#86EFAC", "#4338CA"),
    ("Solaris Magenta", "#0C080B", "#191117", "#F0ABFC", "#EA580C"),
    ("Boreal Amber", "#080A09", "#121715", "#FCD34D", "#0D9488"),
    ("Zenith Periwinkle", "#08090E", "#121420", "#A5B4FC", "#10B981"),
    ("Krypton Cherry", "#090A08", "#141712", "#4ADE80", "#DB2777"),
    ("Mirage Peach", "#0B0909", "#181414", "#FED7AA", "#8B5CF6"),
    ("Tundra Electric", "#070A0C", "#11171B", "#38BDF8", "#16A34A"),
    ("Velvet Citrine", "#0A080B", "#171219", "#FEF08A", "#9D174D"),
    ("Prism Turquoise", "#070B0B", "#101819", "#2DD4BF", "#E11D48"),
    ("Cinder Lavender", "#0A090B", "#161418", "#D8B4FE", "#F97316"),
    ("circuit Olive", "#090A07", "#141610", "#D9F99D", "#0284C7"),
    ("Nova Vermilion", "#0C0808", "#1A1212", "#FCA5A5", "#dc2626"),
    ("Subzero Violet", "#07090E", "#111520", "#93C5FD", "#7C3AED"),
    ("Alkali Gold", "#0A0A07", "#161610", "#FDE047", "#0EA5E9"),
    ("Rift Emerald", "#070B08", "#101812", "#6EE7B7", "#C026D3"),
    ("Helios Crimson", "#0C0908", "#1A1312", "#FDBA74", "#E11D48"),
    ("Aether Cyan", "#070A0D", "#10161D", "#A5F3FC", "#4F46E5"),
    ("Monolith Acid", "#080808", "#141414", "#B6F542", "#27272A"),
    ("Monolith Amber", "#090807", "#151311", "#F59E0B", "#292524"),
    ("Monolith Cyan", "#07090A", "#111517", "#22D3EE", "#1E293B"),
    ("Monolith Rose", "#0A0809", "#161214", "#FB7185", "#27272A"),
    ("Monolith Violet", "#09080B", "#141218", "#A78BFA", "#1E1B4B"),
    ("Echo Mint", "#070A09", "#111715", "#A7F3D0", "#0369A1"),
    ("Pulse Apricot", "#0B0908", "#181311", "#FDBA74", "#6D28D9"),
    ("Ion Sky", "#07090C", "#11151B", "#BAE6FD", "#2563EB"),
    ("Terminal Bone", "#090909", "#151515", "#F5F5F4", "#B6F542"),
)

assert len(RAW_PALETTES) == 64


def _hex_to_rgb(hex_color: str) -> tuple[int, int, int]:
    """Decode a #RRGGBB string into a 3-tuple of uint8 values."""
    clean = hex_color.lstrip("#")
    return int(clean[0:2], 16), int(clean[2:4], 16), int(clean[4:6], 16)


def relative_luminance(rgb: tuple[int, int, int]) -> float:
    """Compute WCAG 2.1 relative luminance for an RGB triple."""
    channels = []
    for value in rgb:
        norm = value / 255.0
        channels.append(norm / 12.92 if norm <= 0.03928 else ((norm + 0.055) / 1.055) ** 2.4)
    return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]


def contrast_ratio(hex_a: str, hex_b: str) -> float:
    """Compute WCAG 2.1 contrast ratio between two #RRGGBB colors."""
    lum_a = relative_luminance(_hex_to_rgb(hex_a))
    lum_b = relative_luminance(_hex_to_rgb(hex_b))
    lighter, darker = max(lum_a, lum_b), min(lum_a, lum_b)
    return (lighter + 0.05) / (darker + 0.05)


PALETTES: tuple[PaletteEntry, ...] = tuple(
    PaletteEntry(
        id=idx,
        name=name.strip(),
        background=bg.upper(),
        surface=surf.upper(),
        primary=prim.upper(),
        accent=acc.upper(),
    )
    for idx, (name, bg, surf, prim, acc) in enumerate(RAW_PALETTES)
)


def pack_palettes_binary() -> bytes:
    """Pack all 64 palettes into the canonical 768-byte binary table (64 x 4 x 3 RGB bytes)."""
    buf = bytearray()
    for entry in PALETTES:
        for slot in (entry["background"], entry["surface"], entry["primary"], entry["accent"]):
            buf.extend(_hex_to_rgb(slot))
    return bytes(buf)


PALETTES_BINARY_768: bytes = pack_palettes_binary()
assert len(PALETTES_BINARY_768) == 768


def get_palette(palette_id: int) -> PaletteEntry:
    """Return a palette entry by id, clamping out-of-range values modulo 64."""
    return PALETTES[palette_id % 64]
