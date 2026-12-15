# Dual-rail board: parts check (12 Dec 2026)

Board: 12 V adapter in, fixed 5 V (L7805CV) + adjustable 1.25-8 V (LM317T), 8x10 cm, single layer, through-hole.
Each LCSC number below was read on its LCSC product page (link in the last column). Stock figures are from
those pages and change daily.

| Refs | Part | LCSC | MPN (manufacturer) | What the page says | Mount | Stock |
|---|---|---|---|---|---|---|
| C1 C4 C7 | 100 µF 25 V electrolytic | [C44601](https://www.lcsc.com/product-detail/C44601.html) | GR107V025E11RR0VH4FP0 (Chengx) | 100 µF, 25 V, D6.3 x L11 mm, 2.5 mm pitch | TH | 76,140 |
| C2 C3 C5 C6 | 100 nF 50 V ceramic | [C254085](https://www.lcsc.com/product-detail/C254085.html) | CC1H104MC1FD3F6C10MF (Dersonic) | 100 nF, 50 V, Y5V, 5.08 mm pitch | TH | 167,400 |
| D1 D2 D3 | 1N4007 | [C78736](https://www.lcsc.com/product-detail/C78736.html) | 1N4007-TP (MCC) | 1 kV, 1 A, DO-41 | TH (axial) | 10,080 |
| J1 J2 J3 | 2-pin screw terminal | [C474881](https://www.lcsc.com/product-detail/C474881.html) | KF301-5.0-2P | 5 mm pitch, 2 positions | TH | 147,550 |
| R1 | 240 Ω 1/4 W | [C58132](https://www.lcsc.com/product-detail/C58132.html) | MFR0W4F2400A50 (UNI-ROYAL) | 240 Ω, ±1 %, 250 mW, D2.2 x L6.5 | TH | 6,500 |
| R2 | 1.8 kΩ 1/4 W | [C58672](https://www.lcsc.com/product-detail/C58672.html) | MFR0W4F1801A50 (UNI-ROYAL) | 1.8 kΩ, ±1 %, 250 mW | TH | 3,800 |
| RV1 | 5 kΩ trimmer potentiometer | [C60620](https://www.lcsc.com/product-detail/C60620.html) | 3296W-1-502LF (Bourns) | 5 kΩ, ±10 %, 500 mW, 25 turns, SIP-3P 9.5 x 4.8 mm; EasyEDA has it (footprint RES-ADJ-TH_3296W) | TH | 14,870 |
| U1 | L7805CV | [C111887](https://www.lcsc.com/product-detail/C111887.html) | L7805CV (ST) | 5 V, 1.5 A, TO-220 | TH | 76,005 |
| U2 | LM317T | [C361026](https://www.lcsc.com/product-detail/C361026.html) | LM317T (ST) | 1.2-37 V adjustable, 1.5 A, TO-220AB-3 | TH | 1,301 |

## Things to know before ordering
- **RV1 is a 25-turn screwdriver trimmer** (Bourns 3296W), not a knob potentiometer. It replaces the CTR part C42414342, which LCSC lists but EasyEDA does not have (the EasyEDA check failed on it on 12 Dec). If a knob is wanted, pick another 5 kΩ part and run `python -m agents.bom_verifier --lcsc <number>` first.
- **Heat:** the design report says the 5 V rail dissipates about 3.0 W and the adjustable rail about 4.9 W at 0.5 A each, so both TO-220 regulators need a heatsink.
- Checked in EasyEDA on 12 Dec 2026 with `--verify`: 8 of 9 numbers were found and read correctly; the 9th (the old pot) is the one replaced above.
- The mounting type of the diode, L7805CV and LM317T is not printed on their pages: DO-41 and TO-220 are leaded packages, so they are through-hole by package. EasyEDA's footprint name is the second check.

## How this is verified in EasyEDA
`python -m pipeline --example dual_rail --verify` asks EasyEDA about every number above (exists, through-hole footprint,
resistor value and power). `python -m agents.bom_verifier output/dual_rail/netlist.json --pins` also checks the symbol pin
names. Run it with EasyEDA and the bridge open and keep the printed report with the sprint evidence.

`tests/test_dual_rail_parts.py` fails if one of these numbers is changed in `data/components.json`.
