"""AstroEntity: Vedic astrology analyst backed by deterministic Python ephemeris calculations."""

from __future__ import annotations

from typing import Any, Dict

from akash_llm.entities.base import BaseEntity, EntityContext


class AstroEntity(BaseEntity):
    """Specialist entity for Vedic horoscope, Vimshottari Dasha, and Sidereal transits."""

    domain: str = "ASTRO"
    prompt_filename: str = "astro_system.txt"
    react_tool_names: tuple[str, ...] = ("compute_birth_and_current_transits", "compute_vedic_chart")

    async def build_live_state(self, ectx: EntityContext) -> Dict[str, Any]:
        chart = ectx.registry.invoke(self.domain, "compute_birth_and_current_transits")
        return {
            "domain": self.domain,
            "now_utc": chart["current_transit"]["timestamp_utc"],
            "now_ist": chart["current_transit"]["timestamp_ist"],
            "ASTRO_CHART": chart,
        }

    def offline_fallback(self, ectx: EntityContext, live_state: Dict[str, Any]) -> str:
        chart = live_state.get("ASTRO_CHART") or {}
        natal = chart.get("natal") or {}
        dasha = chart.get("vimshottari_dasha") or {}
        cur = chart.get("current_transit") or {}
        return (
            f"### Transit & Chart Snapshot\n"
            f"- **Natal Baseline:** {natal.get('birth_date')} ({natal.get('birth_place')}) | Natal Moon: `{natal.get('moon_sign')}` (`{natal.get('moon_nakshatra')}`)\n"
            f"- **Active Vimshottari Dasha:** **{dasha.get('mahadasha')} MD / {dasha.get('antardasha')} AD**\n"
            f"- **Current Sidereal Transit ({cur.get('engine')}):** Moon in `{cur.get('moon_sign')}` (`{cur.get('moon_nakshatra')}`), Sun in `{cur.get('sun_sign')}`, {cur.get('paksha')} Tithi #{cur.get('tithi_number')}"
        )
