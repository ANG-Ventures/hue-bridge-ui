# Fonts (SIL Open Font License 1.1)

Self-hosted so the page loads with `default-src 'none'` and leaks nothing to Google.
Static instances cut from the upstream variable fonts with fontTools
(`varLib.instancer`, then a latin subset to woff2, features kern/liga/tnum/calt).

| file | version | source | axes |
|---|---|---|---|
| outfit-{400,500,600}.woff2 | 1.100 | https://github.com/google/fonts/raw/main/ofl/outfit/Outfit%5Bwght%5D.ttf (sha256 fc7287273e66929776e2ba54f144fe699080bec29f61bf649d70d871468aeade) | wght |
| nunitosans-{400,600}.woff2 | 3.101 | https://github.com/google/fonts/raw/main/ofl/nunitosans/NunitoSans%5BYTLC,opsz,wdth,wght%5D.ttf (sha256 f934d7142fb4784bf828da485b7dcbd90c0c80d514e9d49a5da0ed3a1ae2491d) | wght, wdth 100, opsz 12, YTLC 500 |

Version is the font's own version string (name ID 5), read from each woff2 here.

Outfit: Copyright 2021 The Outfit Project Authors (https://github.com/Outfitio/Outfit-Fonts).
Nunito Sans: Copyright 2016 The Nunito Sans Project Authors (https://github.com/Fonthausen/NunitoSans).
License text: `OFL.txt` here (both copyright lines) and https://openfontlicense.org. Neither upstream declares a Reserved Font Name.
