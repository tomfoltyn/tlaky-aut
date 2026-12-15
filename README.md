# TPMS Zero

Tlak a teplota pneumatik na M5Stack Cardputer Zero s modulem CC1101. Aplikace
jen přijímá, nic nevysílá.

## Instalace

1. Vypni Zero, nasaď modul, našroubuj anténu pro 433 MHz a zapni ho.
2. Připoj Zero k internetu a v terminálu spusť:

       curl -fsSL https://raw.githubusercontent.com/tomfoltyn/tlaky-aut/main/install.sh | sudo sh

   Stejný příkaz později nainstaluje novou verzi. Uložená auta zůstanou.

3. Restartuj Zero. Aplikace je v menu jako **TPMS Zero**.

## První použití

1. **N** – nastav značku auta a tlaky podle štítku na autě (bývá ve dveřích
   nebo na víčku nádrže).
2. **S** – najdi senzory. Ve stojícím autě většinou spí, takže popojeď, nebo
   u jednoho kola na chvíli upusť trochu vzduchu. Ozve se jen to kolo, takže
   hned víš, které to je.
3. **Enter** – přiřaď senzor ke kolu. Nejde to, dokud aplikace nezachytí dvě
   vysílání se stejným ID.

Po přiřazení všech čtyř kol poslouchá aplikace v přehledu jen ta tvoje.
Číslo senzoru bývá vytištěné na jeho těle a umí ho vypsat i pneuservis.

Vpravo nahoře je vidět stav modulu: zelená tečka znamená, že odpovídá.
Aplikace to kontroluje každé dvě sekundy a výpadek ohlásí.

Šipky fungují i bez Fn (F, X, Z, C).

## Co nečte

- Auta, která tlak jen odhadují z otáček kol (ABS). V kolech nic nevysílá.
  Týká se to i řady Škodovek. Poznáš to tak, že auto neukazuje tlak v barech a
  v menu se po dohuštění jen ukládá nebo resetuje.
- Čepičky na ventilky přes Bluetooth.
- Senzory, pro které nemá dekodér. Ty jde nahrát klávesou **R** ve skenu.

## Neznámý signál

Když sken zachytí silný signál a nic z něj nepřečte, napíše jeho sílu a délku.
Krátký může být senzor, dlouhý je spíš klíč od auta nebo ovladač. Klávesa **R**
uloží posledních 30 silných signálů a minutu přidává další. Můžou v tom být
i signály cizích aut.

Údaj je informativní. Před huštěním přeměř tlak tlakoměrem.

## Když něco nejde

    tpms-zero --diag              # ověří modul a vypisuje senzory
    tpms-zero --dekoduj SOUBOR    # rozebere záznam z klávesy R
    tpms-zero --demo              # simulovaná data

Vedle názvu profilu vypíše `--diag` rychlost příjmu. Když je blízko hodnoty
v závorce, čip přijímá správně. Data, záznamy i `chyba.log` jsou v
`~/.local/share/tpms-zero/`.

## Ověření dekodérů

Porovnáno s výstupem rtl_433:

- skutečné nahrávky: Renault, Citroën, Jeep, Toyota (dva typy), Ford, BMW,
  Audi, Mercedes, Nissan, Honda, Hyundai Elantra, Abarth, Opel a GM
  (Schrader EG53MA4), Schrader, Schrader SMD3MA4, GM, Steelmate, Truck,
  Jansite Solar
- uměle složené rámce: Hyundai i30 (VDO), Kia, BMW gen. 3, Porsche,
  Renault 0435R, AVE, Airpuxem
- neověřeno: TRW, Schrader Motorcycle, Jansite, TyreGuard

## Vývoj

    python3 -m unittest discover -s tests
    packaging/build_deb.sh

| Soubor | Co dělá |
|---|---|
| `decoders.py` | rámce senzorů a jejich kontrolní součty |
| `radio.py` | CC1101 přes SPI, zapojení modulů |
| `scanner.py` | proces na pozadí, střídání profilů, záznam |
| `store.py` | auta, kola, limity |
| `ui.py`, `screen.py` | obrazovky, displej, klávesnice |
| `demo.py` | simulovaný přijímač |

Licence GPL-2.0-or-later (dekodéry pocházejí z rtl_433). Písmo Barlow: OFL.
