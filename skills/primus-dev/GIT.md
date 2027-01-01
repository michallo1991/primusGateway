# Git przez `git.*` i `agent.exec`

W tej konfiguracji dostępny jest moduł `git` (narzędzia `git.*`, tylko odczyt) oraz komendy Git przez `agent.exec` w workspace `world`. Repozytoria i ich aliasy sprawdź przez `git.repos` (albo `git.info` jeśli widoczne w `tools.list`); nie zgaduj aliasów ani ścieżek. Do zapisów (checkout, add, commit, push) używaj `agent.exec` z **dokładnym tokenem komendy** zwróconym w `agent.info` (pole `commands`, np. `C:\Program Files\Git\cmd\git.exe`). Nie używaj `shell`/`command`, jeśli `agent.info` pokazuje `shell: false`.

## Odczyt przez `git.*`

Narzędzia `git.*` są read-only i nie wymagają uruchamiania procesu przez `agent.exec`:

- `git.repos` — lista skonfigurowanych repozytoriów/aliasów.
- `git.status` — status worktree (alias repo, opcjonalne ścieżki).
- `git.head` — bieżący HEAD/gałąź.
- `git.branches`, `git.tags` — lista gałęzi/tagów.
- `git.files`, `git.read`, `git.show` — pliki i zawartość z rewizji.
- `git.search`, `git.log`, `git.diff` — wyszukiwanie, historia i diff.

Niezależne odczyty (np. `git.status`, `git.head`, `git.log`) możesz połączyć w jednym `tools.batch` (do 16 wywołań). Przed użyciem nieznanego narzędzia sprawdź schemat przez `tools.describe`.

## Bezpieczeństwo

- `git status`, `git diff`, `git log`, `git.*` są tylko do odczytu; commity, zmiany gałęzi i push wykonuj tylko gdy wynika to z zadania.
- Nie commituj sekretów, plików `.env`, kluczy, tokenów, danych prywatnych spoza zakresu. Sprawdź `git status --short` i `git diff --stat` przed `git add`.
- Dodawaj konkretne pliki (`git add <ścieżka>`), nie `git add -A`/`git add .`, chyba że użytkownik wyraźnie prosi i sprawdziłeś listę zmian.
- Nie pushuj bezpośrednio na `main` (chyba że użytkownik wyraźnie tak każe); pracuj na gałęzi `agent/...` lub `fix/...`.
- Nigdy nie używaj `--force`, `--force-with-lease`, `reset --hard`, `clean -fd` ani przepisywania historii bez wyraźnej zgody operatora.
- Jeżeli komenda zwróci `command_not_allowed`, `path_denied`, `repository_read_only` lub `shell_not_allowed`, zatrzymaj się i zgłoś to; nie próbuj obejść polityki.

## Przydatne wywołania `agent.exec`

Zakładając, że `GIT` to token z `agent.info`, a `wait` 0–20 (dla szybkich komend 10–20; dla dłuższych `wait: 0` + `agent.job_status`; dla krótkich możesz od razu użyć `wait: 20`):

```json
{"op":"tools.call","args":{"tool":"agent.exec","arguments":{"workspace":"world","argv":["<GIT>","status","--short","--branch"],"wait":20}}}
{"op":"tools.call","args":{"tool":"agent.exec","arguments":{"workspace":"world","argv":["<GIT>","diff","--stat"],"wait":20}}}
{"op":"tools.call","args":{"tool":"agent.exec","arguments":{"workspace":"world","argv":["<GIT>","diff"],"wait":20}}}
{"op":"tools.call","args":{"tool":"agent.exec","arguments":{"workspace":"world","argv":["<GIT>","log","-5","--oneline"],"wait":20}}}
{"op":"tools.call","args":{"tool":"agent.exec","arguments":{"workspace":"world","argv":["<GIT>","checkout","-b","fix/issue-326"],"wait":20}}}
{"op":"tools.call","args":{"tool":"agent.exec","arguments":{"workspace":"world","argv":["<GIT>","add","narzedzia/plik.py","tests/test_plik.py"],"wait":20}}}
{"op":"tools.call","args":{"tool":"agent.exec","arguments":{"workspace":"world","argv":["<GIT>","commit","-m","fix: opis zmiany (Fixes #326)"],"wait":20}}}
{"op":"tools.call","args":{"tool":"agent.exec","arguments":{"workspace":"world","argv":["<GIT>","push","-u","origin","fix/issue-326"],"wait":20}}}
```

- `argv` to lista stringów; każdy argument (w tym wiadomość commita) jest osobnym elementem. Nie używaj potoków `|`, przekierowań ani `&&` — nie ma shella.
- `agent.exec` zwraca pierwszą stronę outputu do 32 000 znaków; jeżeli output jest dłuższy lub proces nadal działa, użyj `agent.job_status` z `offset`/`next` (limit do 64 000, domyślnie 16 000).
- Push może wymagać skonfigurowanych poświadczeń Git na komputerze operatora; jeśli się nie uda, zgłoś błąd i nie próbuj obejść.
- Dla nowego zadania w osobnym worktree możesz użyć istniejącego aliasu workspace'u; nie twórz własnych ścieżek poza workspace'em.
