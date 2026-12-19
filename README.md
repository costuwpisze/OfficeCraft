# OfficeCraft

Hub z narzędziami open source (PDF, CAD, modelowanie 3D), które działają **w przeglądarce** -
jako gotowe buildy WebAssembly od autorów albo kompilowane przez hub ze źródeł. Strona pobiera
najnowsze wydania z GitHuba, buduje brakujące aplikacje i sama je wdraża.

- Strona główna: lista narzędzi (przycisk → podstrona z narzędziem)
- Podstrona narzędzia: pasek (wersja, nowa karta, pełny ekran) + aplikacja w `iframe`
- Ukryta strona `/admin/`: stan wersji + ręczne uruchomienie aktualizacji
- Codzienna automatyczna synchronizacja (GitHub Actions, cron)

Koszt: **0 zł**. Całość działa na GitHubie - GitHub Pages (strona) + GitHub Actions (pobieranie
i wdrażanie buildów). Żadnych sekretów w repozytorium, żadnych serwerów.

---

## 1. Dodanie narzędzia

Otwórz `tools.txt` i dopisz **akapit** - link do repozytorium, a pod nim opcjonalnie opis:

```
https://github.com/storytold/pdfcraft
Czytaj, porządkuj, łącz i zabezpieczaj pliki PDF - w przeglądarce.

https://github.com/storytold/cadcraft
Rysowanie 2D i 3D w stylu AutoCADa: warstwy, wymiary, kresowanie, DXF - w przeglądarce.

https://github.com/tangency-labs/solidcraft
Parametryczne modelowanie 3D w stylu SolidWorksa - w przeglądarce.
```

Akapity rozdziela pusta linia. Opis może być zapisany wieloma wierszami - każdy wiersz
trafia na kartę jako osobna linia (`<br>`). Jeśli opisu nie podasz, hub pokaże opis
z repozytorium.

To wszystko. Przy najbliższej synchronizacji skrypt sam:

- sprawdzi najnowsze **wydanie stabilne** (prerelease/nightly są pomijane),
- znajdzie w nim asset `<nazwa-repo>-web-<wersja>.zip`,
- go pobierze, rozpakuje i wgra na stronę,
- doda kartę na hubie i podstronę `/tool/<nazwa-repo>/`,
- dobierze nazwę, ikonę i link do projektu.

Jeśli dane repozytorium nie ma buildu webowego, narzędzie pokaże się na hubie jako
przygaszona karta „brak wersji webowej”, a w `/admin/` jako „pominięte” - reszta synchronizacji
przebiega normalnie. Wyjątkiem jest wpis z `build=` (patrz niżej): wtedy aplikacja jest
kompilowana ze źródeł i hostowana lokalnie jak pozostałe.

Opcjonalne ustawienia (po `|`, nie trzeba używać):

```
https://github.com/storytold/xyz | label=XYZ | page=https://… | icon=https://… | asset=xyz-web-{v}.zip
```

| Pole | Znaczenie |
|---|---|
| `id` | identyfikator w adresach (domyślnie nazwa repozytorium) |
| `label` | nazwa na stronie |
| `page` | link do strony projektu |
| `icon` | własna ikona (URL albo `/assets/…` z katalogu `site/`); trafia też do manifestu PWA jako 512 px (URL jest skalowany z zachowaniem proporcji, plik lokalny powinien mieć 512 px) |
| `asset` | wzorzec nazwy pliku; `{v}` = wersja, `{id}` = identyfikator |
| `repo` | jawne `owner/repo`, gdy link nie jest adresem GitHuba |
| `build` | przepis kompilacji WASM ze źródeł: `sparrow-studio` albo `fieldcraft-web` |

### Aplikacje budowane ze źródeł (`build=`)

Nie każde narzędzie publikuje gotowy ZIP webowy w wydaniu na GitHubie. Dla takich projektów
hub klonuje repozytorium, kompiluje WebAssembly i hostuje wynik u siebie - dokładnie tak samo
jak pozostałe aplikacje, pod `/apps/<id>/`, z podstroną `/tool/<id>/`, PWA i obsługą plików.

```
https://github.com/JeroenGar/sparrow-studio | id=sparrow | build=sparrow-studio | label=Sparrow | icon=/assets/icons/sparrow-512.png
```

Przepisy kompilacji leżą w `scripts/build_web.py` (`RECIPES`). Każdy określa repozytorium,
gałąź/tag, katalog wyniku i toolchain:

| Przepis | Źródło | Wynik | Toolchain |
|---|---|---|---|
| `sparrow-studio` | `JeroenGar/sparrow-studio`, gałąź `main` | `web/dist` | Node 24, Rust stable + `nightly-2026-08-30` (rust-src), wasm-pack 0.15.0 |
| `fieldcraft-web` | `tangency-labs/fieldcraft`, gałąź `main` (tylko wydany kod) | `dist/web` | Rust 1.99.1, Trunk 0.21.14 |

Skrypt zapamiętuje commit źródła (`build_key` w manifeście), więc codzienna synchronizacja
kompiluje ponownie tylko wtedy, gdy źródło naprawdę się zmieniło. Nowy przepis dodaje się
w `RECIPES` oraz w workflow (toolchain i cache).

FieldCraft buduje `trunk build --release` z `CARGO_PROFILE_RELEASE_DEBUG=false` i z
wyłączonym `wasm-opt` (`data-wasm-opt="0"` w `index.html` przed kompilacją). Profil release
autora trzyma tabele linii (dla raportów awarii wersji desktopowej), a gotowy moduł Rusta ma
wtedy 1,24 GB, z czego 941 MB to DWARF. Po ich wyłączeniu zostaje ~300 MB, ale sam
`wasm-opt -Oz` nadal potrzebuje kilkunastu GB pamięci: standardowy runner GitHuba (16 GB)
ginie w całości ~45 min po kompilacji (SIGTERM, exit 143, brak śladu w logu), dlatego autor
buduje to na maszynie 16 vCPU. U nas `wasm-opt` jest wyłączony - wasm jest ~80 MB większy,
ale build mieści się w pamięci i trwa minuty, nie dziesiątki minut.

Od wersji 0.11.0 FieldCraft kompiluje craty `solidcore-*` z SolidCrafta, przy których jeden
`rustc` zajmuje ~5,5 GB. Dlatego przepis kompiluje w 2 zadaniach naraz (`CARGO_BUILD_JOBS=2`,
zmiana przez `FIELDCRAFT_BUILD_JOBS`). Dodatkowo `build_web.py` ma strażnika: gdy wolnej
pamięci (RAM + swap) zostaje mniej niż 800 MB albo miejsca na dysku mniej niż 1,5 GB, przerywa
build tej aplikacji. Wtedy zostaje ona przy poprzedniej wersji, a reszta narzędzi się wdraża
(zamiast utraty całego runnera).

---

## 2. Jak to działa

```
tools.txt ──► scripts/sync_tools.py ──► site-out/apps/<id>/   (rozpakowane buildy z ZIP-ów)
                          │             site-out/manifest.json (wersje)
                          │
                          ├─────► scripts/build_web.py ──► site-out/apps/<id>/  (buildy WASM ze źródeł)
                          │                               site-out/manifest.json (wpisy build)
                          │                               site-out/.deploy-needed
                          ▼
                scripts/build_site.py ──► site-out/index.html, /tool/<id>/, /admin/
                          │
                          ▼
              actions/upload-pages-artifact ──► actions/deploy-pages ──► GitHub Pages
```

Przebieg `sync_tools.py`:

1. pyta API GitHuba o najnowsze wydanie każdego narzędzia,
2. porównuje wersję z wdrożoną (manifest z żywej strony albo plik `--state`),
3. **pobiera tylko narzędzia, których wersja się zmieniła**,
4. rozpakowuje ZIP (z pominięciem górnego folderu) do `site-out/apps/<id>/` i przelicza
   absolutne ścieżki `/<folder>/` na `./` (buildy publikowane pod własną ścieżką, np. OpenCADStudio pod `/app/`),
5. zapisuje `manifest.json`; wpisy z `build=` zostawia `build_web.py`.

Następnie `build_web.py` sprawdza commit źródła każdej aplikacji z `build=` i kompiluje tylko
zmienione. Wynik trafia do `site-out/apps/<id>/`, a wpis (wersja, rozmiar, ikona, link) do
tego samego manifestu.

Jeśli żadne narzędzia się nie zmieniły, skrypty nie pobierają i nie kompilują nic -
przebieg kończy się komunikatem `DEPLOY: niepotrzebny - bez zmian`, a akcja pomija wdrożenie.

Wymuszenie ponownego pobrania (np. gdyby plik się uszkodził): akcja → **Run workflow** →
zaznacz `force`.

### Instalacja jako aplikacja (PWA) i otwieranie plików

Każdy build w `apps/<id>/` dostaje przy każdym wdrożeniu `manifest.webmanifest` (nazwa, ikony
192/512, `display: standalone`) oraz `file_handlers` - listę rozszerzeń, które dana aplikacja
obsługuje. Jeśli aplikacja ma już własny manifest (np. `app.webmanifest` OpenCADStudio),
wpisy trafiają do niego - strona nie dostaje drugiego linku `rel="manifest"`. Dzięki temu po zainstalowaniu w Edge/Chrome ("Zainstaluj aplikację") system
rejestruje ją jako program do tych plików i dwuklik otwiera je w aplikacji.

Dopisywanie odbywa się w `scripts/build_site.py` (funkcja `prepare_apps`), więc po każdej
nowej wersji rozpakowanej z ZIP-a manifest i skrypt są tworzone od nowa. Rozszerzenia są
zdefiniowane w `scripts/pwa.py` (`FILE_TYPES`); własny manifest narzędzia (np. SolidCraft)
jest zachowywany, a tylko uzupełniany. Ikona 512 px pochodzi z buildu, z `icon=` w `tools.txt`
albo z zaszytych ścieżek repozytorium; mniejsza wersja 192 px powstaje z niej automatycznie.

Plik z systemu trafia do aplikacji przez File Handling API (`launchQueue`); dołączany
`officecraft-pwa.js` podaje go aplikacji jako przeciągnięcie pliku na kanwę.

Ten sam skrypt obsługuje przycisk **„Zainstaluj jako aplikację"** na stronie narzędzia:
otwiera on `apps/<id>/?install=1`, gdzie pojawia się panel z przyciskiem wywołującym
systemowy dialog instalacji (PWA instaluje się tylko ze strony najwyższego poziomu,
nie z iframe podglądu).

---

## 3. Wdrożenie (jednorazowo)

1. Utwórz **publiczne** repozytorium `OfficeCraft` na GitHubie.
   Publiczne jest konieczne: GitHub Pages w prywatnym repozytorium wymaga planu Pro.
2. Wypchnij pliki na gałąź `main`.
3. W repozytorium: **Settings → Pages → Build and deployment → Source: GitHub Actions**.
   Przy pierwszym uruchomieniu kliknij w podpowiedzi **Configure Pages → GitHub Actions**.
4. Wypchnij zmiany na `main` - workflow uruchomi się sam przy zmianie `site/`,
   `scripts/`, `tools.txt` lub samego workflow. Pierwszy przebieg pobierze buildy z ZIP-ów,
   skompiluje Sparrow i FieldCraft (kilkanaście minut) i wgra kilkaset MB na Pages.
   Kolejne korzystają z cache buildów i kompilują tylko zmienione źródła.

Adres strony: `https://<twoj-nick>.github.io/<nazwa-repo>/` (przy repo `OfficeCraft`:
`https://<twoj-nick>.github.io/OfficeCraft/`).

Strona `/admin/` nie jest nigdzie linkowana i jest wykluczona z indeksowania
(`robots.txt` + `noindex`).

### Fork - własna kopia na Twoim koncie

1. Na GitHubie otwórz repozytorium i kliknij **Fork → Create fork**. Nazwa może zostać
   `OfficeCraft` (najprościej) - inna też zadziała, bo adresy stron i akcji są liczone
   z repozytorium, w którym działają.
2. W swoim forku wejdź w **Actions**. Jeśli pojawi się komunikat, że workflowy są wyłączone,
   kliknij **I understand my workflows, go ahead and enable them**.
3. **Settings → Pages → Build and deployment → Source: GitHub Actions**.
4. W **Actions → Sync tools** kliknij **Enable workflow**. W forku harmonogram (cron) jest
   domyślnie wyłączony - bez tego kroku codzienna synchronizacja nie ruszy (ręczne
   **Run workflow** działa od razu).
5. Wypchnij zmianę na `main` albo uruchom **Run workflow** - pierwszy przebieg pobierze
   buildy i wdroży stronę.

Ważne przy forku:

- Repozytorium musi być **publiczne** - GitHub Pages dla prywatnych wymaga planu Pro.
- Workflow zakłada gałąź `main`. Jeśli Twój fork ma inną, popraw `branches: [main]`
  i `GITHUB_REF_NAME` w `.github/workflows/sync-tools.yml`.
- Własna domena: ustaw zmienną repozytorium `SITE_URL` (**Settings → Secrets and variables →
  Actions → Variables**) na pełny adres, np. `https://office.example.com/`. Bez niej adres
  jest brany z `GITHUB_REPOSITORY`.
- Token z sekcji 4 twórz dla **swojego** forka (`Only select repositories` → Twoja kopia).
- Aby brać aktualizacje z oryginału:

  ```bash
  git remote add upstream https://github.com/costuwpisze/OfficeCraft.git
  git fetch upstream
  git merge upstream/main
  ```

---

## 4. Strona `/admin/` - ręczna aktualizacja

Dwa sposoby uruchomienia synchronizacji:

**A. Przez GitHub (bez tokenów)** - przycisk *Uruchom przez GitHub* otwiera
`github.com/<owner>/<nazwa-repo>/actions/workflows/sync-tools.yml`, gdzie logujesz się
normalnie do GitHuba i klikasz **Run workflow**.

**B. Tokenem (PAT)** - *Personal Access Token* to „hasło do API GitHuba": długi ciąg znaków,
który dowodzi, że to Ty, działa tylko na to, co mu dasz, ma datę ważności i można go
unieważnić w każdej chwiej. Tworzysz go w GitHub → **Settings → Developer settings →
Personal access tokens → Fine-grained tokens → Generate new token**:

- nazwa: `OfficeCraft`
- ważność: 90 dni (lub dłużej)
- **Resource owner:** Twoje konto
- **Repository access: Only select repositories → Twoja kopia** (np. `OfficeCraft`)
- **Repository permissions:**
  | Uprawnienie | Poziom | Po co |
  |---|---|---|
  | **Contents** | Read and write | `git push` (wypychanie plików) |
  | **Actions** | Read and write | uruchamianie i odczyt przebiegów workflow (`/admin/`) |
  | **Workflows** | Read and write | `git push` plików z `.github/workflows/` (Twój pierwszy commit zawiera workflow) |
- **Generate token** → skopiuj token (widoczny tylko raz)

Jeden token wystarczy na oba zastosowania. Uprawnienia **Pages** nie są potrzebne -
wdrażanie na strony robi sam workflow na automatycznym `GITHUB_TOKEN`.

Sprawdzenie tokenta:

```bash
curl -s -H "Authorization: Bearer TWOJ_TOKEN" https://api.github.com/repos/TWOJ-NICK/NAZWA-REPO | head -3
```

Przy `git push` po HTTPS: login = Twój nick, hasło = token (GitHub nie przyjmuje hasła konta).
Token możesz zapamiętać, żeby nie wklejać go za każdym razem:

```bash
git config --global credential.helper store    # zapisuje w ~/.git-credentials (tekstem!)
```

Alternatywa bez tokenu do pchania: **SSH** (`git remote add origin git@github.com:TWOJ-NICK/OfficeCraft.git`).

Token wklejasz w polu na stronie `/admin/`. Trzymany jest w `sessionStorage` (znika po
zamknięciu karty) i wysyłany **wyłącznie do `api.github.com** - nigdzie indziej.

Panel pokazuje też, dla każdego narzędzia, wersję wdrożoną i wersję najnowszą na GitHubie
(zielona „aktualne" / niebieska „nowa wersja"), więc widzisz, czy jest co aktualizować,
zanim cokolwiek uruchomisz.

---

## 5. Uruchomienie lokalnie (do testów)

```bash
python3 scripts/sync_tools.py --out site-out --dry-run   # tylko sprawdzenie wersji
python3 scripts/sync_tools.py --out site-out               # pobranie i rozpakowanie
python3 scripts/build_web.py --out site-out --revs         # plan buildów ze źródeł (bez kompilacji)
python3 scripts/build_web.py --out site-out --build        # kompilacja zmienionych aplikacji WASM
python3 scripts/build_site.py --out site-out               # złożenie strony
python3 -m http.server 8000 --directory site-out          # podgląd na http://localhost:8000
```

Wymagania: Python 3.9+ (tylko biblioteka standardowa). Do testów z pobieraniem wystarczy
konto bez tokenu; limit API GitHuba to 60 zapytań na godzinę na adres IP.

Do lokalnej kompilacji aplikacji z `build=` potrzebne są toolchainy z tabeli wyżej
(Node 24 + npm, Rust stable/1.99.1/nightly-2026-08-30 z targetem `wasm32-unknown-unknown`,
wasm-pack 0.15.0, Trunk 0.21.14). W GitHub Actions instaluje je workflow, a wynik
(`.build/target`, `~/.cargo`) jest cache'owany między przebiegami. Klucz cache to stała
`WASM_CACHE` z workflow (`rust-1.99.1-trunk-0.21.14`) - podbija się go tylko przy zmianie
toolchainu, więc edycje skryptów nie kasują ciepłego targetu. `--revs` nie wymaga
żadnego toolchainu - sprawdza tylko `git ls-remote`.

---

## 6. Ograniczenia, o których warto wiedzieć

| | |
|---|---|
| Rozmiar strony | ~1,5 GB (12 narzędzi; FieldCraft ~280 MB, OpenCADStudio 232 MB). GitHub Pages deklaruje miękki limit 1 GB - dotychczasowe wdrożenia przechodzą |
| Kompilacja ze źródeł | Sparrow i FieldCraft są budowane z kodu (Rust/WASM) w Actions; Sparrow trwa ~10 min, FieldCraft ~30–45 min przy pierwszym przebiegu, kolejne korzystają z cache Cargo |
| Rozmiar FieldCrafta | bez `wasm-opt` wasm ma ~280 MB zamiast 199 MB (deploy i tak się mieści; appka działa identycznie) |
| Pasmo | miękki limit GitHuba: **100 GB miesięcznie**. Jedno uruchomienie SolidCraft to ~51 MB, FieldCraft ~280 MB, więc ~350 uruchomień FieldCrafta miesięcznie |
| Typ MIME `.wasm` | GitHub Pages podaje `application/wasm`; gdyby podał inny, aplikacja i tak ruszy (wolniej, bez streamingu) - kod glue ma na to fallback |
| Cron Actions | uruchamia się z opóźnieniem do ~1 h; **wyłącza się po 60 dniach bez aktywności repozytorium** - dlatego jest `/admin/` |
| Cache buildów | `site-out/apps` (~120 MB) jest odtwarzany między przebiegami, więc codzienna synchronizacja pobiera tylko nowe wersje |
| Aktualizacja | zwykle 1–3 min (pobranie i wgranie ~1,4 GB); przy zmianie źródeł dłużej, bo dochodzi kompilacja |
| Service worker SolidCraft | wymaga, aby cały build leżał w jednym katalogu - dlatego buildy są w `/apps/<id>/`, nietknięte |

Licencje i pliki `NOTICE` autorów są zachowane w katalogach `/apps/<id>/`; buildy z ZIP-ów
są wdrażane w oryginalnej postaci, a buildy ze źródeł powstają z niezmienionego kodu
z repozytorium (zapisany commit w `build_sha`).

---

## 7. Struktura repozytorium

```
tools.txt                      lista narzędzi (linki + opisy)
site/                          szablony i style stron
  hub.template.html            strona główna
  tool.template.html           podstrona narzędzia
  admin.template.html          strona administracyjna
  assets/                      CSS, JS i lokalne ikony (assets/icons/)
scripts/
  common.py                    wspólne: parser konfiguracji, szablony, manifest
  sync_tools.py                sprawdzanie wersji, pobieranie, rozpakowywanie
  build_web.py                 kompilacja aplikacji WASM ze źródeł (build=)
  build_site.py                składanie witryny
  pwa.py                       manifest PWA + otwieranie plików z systemu
.github/workflows/
  sync-tools.yml               cron + ręczne uruchomienie + wdrożenie na Pages
```
