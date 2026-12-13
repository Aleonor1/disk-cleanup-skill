# disk-cleanup

Skill pentru Claude Code care face curat pe disc. Claude analizează ce ocupă spațiu, îți arată un plan și mută doar ce aprobi într-o carantină de unde poți recupera orice. Nimic nu se șterge definitiv fără un "da" separat.

Merge pe Windows, macOS și Linux. Are nevoie doar de Python 3.10 sau mai nou, fără alte pachete.

## Cum lucrează

1. **Scanare.** Doar citește, nu schimbă nimic. Găsește cache-uri, fișiere temporare, loguri, coșul de gunoi, resturi de la proiecte (`node_modules`, `target`, `.venv`), fișiere mari, descărcări vechi și duplicate.
2. **Analiză.** Claude împarte tot ce găsește în trei grupe, cu mărimi și motive:
   - **A. Sigur de șters:** se reface singur.
   - **B. Decizia ta:** dispare definitiv după ștergere.
   - **C. Nu se atinge.**
3. **Planul.** Ți-l arată și se oprește. Răspunzi de exemplu "A", "A și 7, 9", "tot" sau "nimic".
4. **Carantină.** Ce aprobi se mută în `~/.disk-cleanup-quarantine`, câte un lot pentru A și unul pentru B.
5. **Ștergere definitivă.** Abia acum se eliberează spațiul, și doar după ce spui "da" pentru lotul respectiv. Pentru B e recomandat să aștepți o săptămână.

Scriptul refuză singur:
- folderul personal întreg (home) și folderele principale din el, întregi (Documents, Desktop, Downloads, Library, AppData);
- un folder de cache în sine (se golește cu `<folder>/*`);
- istoricul git;
- cheile SSH, parolele și certificatele;
- folderul `.claude`;
- discul virtual Docker;
- orice e în afara folderului personal și a folderului temporar.

## Instalare

Clonezi repo-ul și copiezi folderul `disk-cleanup` în skill-urile tale personale. Așa e disponibil în orice folder pornești Claude Code.

macOS sau Linux:

```bash
git clone https://github.com/Aleonor1/disk-cleanup-skill.git
mkdir -p ~/.claude/skills
cp -R disk-cleanup-skill/disk-cleanup ~/.claude/skills/
```

Windows (PowerShell):

```powershell
git clone https://github.com/Aleonor1/disk-cleanup-skill.git
New-Item -ItemType Directory -Force $HOME\.claude\skills | Out-Null
Copy-Item -Recurse disk-cleanup-skill\disk-cleanup $HOME\.claude\skills\
```

Pentru o versiune nouă: `git pull` în repo, apoi copiezi din nou folderul.

## Folosire

Pornești `claude` din folderul tău personal și scrii:

| Comandă | Ce face |
| --- | --- |
| `/disk-cleanup` | Scanează tot folderul personal și îți propune un plan |
| `/disk-cleanup <folder>` | La fel, doar pentru un folder |
| `/disk-cleanup restore` | Îți arată loturile din carantină și pune înapoi ce alegi |
| `/disk-cleanup purge` | Îți arată loturile și șterge definitiv doar ce alegi |

Pe macOS, sistemul poate întreba dacă terminalul are voie să deschidă Desktop, Documents sau Downloads. Dacă refuzi, folderul respectiv nu e scanat.

Înainte să golești cache-ul unui browser sau al altei aplicații, închide aplicația.

## Scriptul, direct

Claude rulează `disk-cleanup/cleanup.py`. Îl poți rula și tu:

```bash
python3 cleanup.py scan [--root <folder>]          # raport JSON, nu schimbă nimic
python3 cleanup.py move --dry-run <cale>...        # verifică și măsoară, nu mută
python3 cleanup.py move <cale>... --note "ce e"    # mută în carantină; <folder>/* = ce e în folder
python3 cleanup.py list                            # loturile din carantină
python3 cleanup.py restore <lot> [--item <cale>]   # pune înapoi
python3 cleanup.py purge <lot>... --yes            # șterge definitiv
python3 cleanup.py purge --older-than 7 --yes      # loturile mai vechi de 7 zile
```

Pe Windows, dacă `python3` nu merge, folosește `python` sau `py -3`.

## Teste

```bash
python -m pip install pytest
python -m pytest -q
```

GitHub Actions le rulează pe Windows, macOS și Linux, cu Python 3.10 și 3.13.
