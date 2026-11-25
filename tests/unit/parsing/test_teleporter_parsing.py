"""Unit tests for Teleporter (`b18`) DOM parsing, redaction, and `_spy_aliases` bug fix."""

from __future__ import annotations

from backend.parsing import parse_spy_report_html, parse_teleporter_detail, teleporter_page_to_dict


def test_spy_report_aliases_map_teleporter_to_b18_and_teleportation_to_r14() -> None:
    # German report regression test: previously b16..b18 and r12 were shifted, causing Teleporter -> b17!
    de_html = """
    <html><body>
      <div>Spionagebericht auf Colonia [03:120:09]</div>
      <div>Roheisen: 120.000 Metall: 80.000 Kryptonit: 50.000 Spice: 20.000</div>
      <div>
        Roheisenmine: 25 Hochofen: 20 Kryptonitmine: 24 Spicemine: 18
        Roheisenlager: 10 Metalllager: 11 Kryptonitlager: 12 Spicelager: 13
        Partikelkanone: 4 Partikelschild: 1 Mikrosystembeschleuniger: 2
        Teleporter: 1 Galaxiescanner: 1 Tunnelsystem: 3
      </div>
      <div>
        Bergbautechnik: 14 Energietechnik: 12 Triebwerksforschung: 10
        Raketentriebwerk: 11 Diffusionstriebwerk: 9 Warpantrieb: 10
        Spionagetechnik: 8 Waffentechnik: 13 Schildtechnik: 12
        Zielsysteme: 11 Partikelanalysator: 3 Gravitonforschung: 10
        Teleportation: 6 Schwarzes-Loch-Forschung: 2
      </div>
    </body></html>
    """
    rep_de = parse_spy_report_html(de_html)
    assert rep_de.buildings["b11"] == 10
    assert rep_de.buildings["b12"] == 11
    assert rep_de.buildings["b13"] == 12
    assert rep_de.buildings["b14"] == 13
    assert rep_de.buildings["b15"] == 4
    assert rep_de.buildings["b16"] == 1
    assert rep_de.buildings["b17"] == 2
    assert rep_de.buildings["b18"] == 1
    assert rep_de.buildings["b19"] == 1
    assert rep_de.buildings["b20"] == 3
    assert rep_de.researches["r7"] == 8
    assert rep_de.researches["r11"] == 11
    assert rep_de.researches["r12"] == 3
    assert rep_de.researches["r13"] == 10
    assert rep_de.researches["r14"] == 6
    assert rep_de.researches["r15"] == 2

    # English report also previously misclassified Teleporter into b17 and Teleportation into r12!
    en_html = """
    <html><body>
      <div>Espionage report for Forge [03:120:08]</div>
      <div>Pig iron: 10.000 Metal: 10.000 Kryptonite: 10.000 Spice: 10.000</div>
      <div>Microsystem accelerator (Level 2) Teleporter (Level 1) Galaxy scanner (Level 1)</div>
      <div>Particle analyzer (Level 2) Teleportation (Level 6)</div>
    </body></html>
    """
    rep_en = parse_spy_report_html(en_html)
    assert rep_en.buildings["b17"] == 2
    assert rep_en.buildings["b18"] == 1
    assert rep_en.buildings["b19"] == 1
    assert rep_en.researches["r12"] == 2
    assert rep_en.researches["r14"] == 6


def test_parse_teleporter_detail_tolerant_empty_prose_and_urplasma_separation() -> None:
    empty = parse_teleporter_detail("")
    assert empty.level == 0
    assert empty.particles_current is None
    assert empty.portal_active is None
    assert empty.candidates == ()

    # Must ignore "50.000 particles are required to activate" prose and read actual 12.345 / 50.000 counter + redact sid.
    sample_html = """
    <html><body>
      <div class="page-content">
        <h2>Teleporter (Level 1)</h2>
        <p>50.000 particles are required to open a wormhole.</p>
        <table>
          <tr><td>Loaded particles:</td><td>12.345 / 50.000</td></tr>
          <tr><td>Charge rate:</td><td>+1.250 / h</td></tr>
          <tr><td>Status:</td><td>Wormhole is inactive</td></tr>
        </table>
        <a href="indexInternal.es?action=internalDetail&type=building&id=18&activate=1&sid=secret_tok_99">Activate Teleporter</a>
        <div class="row">
          <a class="urplasma" href="indexInternal.es?action=internalShop&sid=secret_tok_99">
            <img src="img/urplasma.png" alt="Urplasma"/> Boost (10 Urplasma)
          </a>
        </div>
      </div>
    </body></html>
    """
    parsed = parse_teleporter_detail(
        sample_html,
        economy_html="<div>Surplus energy: 2.400</div>",
    )
    assert parsed.level == 1
    assert parsed.particles_current == 12_345
    assert parsed.particles_max == 50_000
    assert parsed.portal_active is False
    assert parsed.charge_rate_text == "+1.250 / h"
    assert parsed.surplus_energy == 2_400
    assert parsed.urplasma_detected is True
    assert "secret_tok_99" not in parsed.html
    assert "secret_tok_99" not in parsed.page_text

    free_cands = [c for c in parsed.candidates if c.activation_like and not c.urplasma_risk]
    paid_cands = [c for c in parsed.candidates if c.urplasma_risk]
    assert len(free_cands) == 1
    assert "Activate Teleporter" in free_cands[0].text
    assert len(paid_cands) >= 1

    serialized = teleporter_page_to_dict(parsed)
    assert serialized["particles_current"] == 12_345
    assert "secret_tok_99" not in str(serialized["html"])
