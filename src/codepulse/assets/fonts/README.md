# Bundled fonts

The default chat, composer, and interface pair the unmodified bundled
Inter variable TrueType fonts (`Inter-Variable.ttf` and `Inter-Italic-Variable.ttf`,
SIL OFL 1.1 in `Inter-OFL.txt`, [Google Fonts source](https://github.com/google/fonts/tree/main/ofl/inter))
for Latin text and digits with `Noto Sans SC` for Simplified Chinese (400 Regular /
500 Medium / 700 Bold). Resource Han Rounded CN remains bundled as an optional
reading choice and cross-platform CJK fallback.

Code, inline code chips, terminal, diff viewer, and monospace technical text use
the unmodified Google Sans Code variable TrueType font (`GoogleSansCode-Variable.ttf`,
SIL OFL 1.1 in `GoogleSansCode-OFL.txt`,
[Google Fonts source](https://github.com/google/fonts/tree/main/ofl/googlesanscode)).

## Additional assets

`GoogleSans-Variable.ttf` and its license (`GoogleSans-OFL.txt`) remain bundled
as an unmodified Google Fonts asset ([source](https://github.com/google/fonts/tree/main/ofl/googlesans)).

Resource Han Rounded CN 0.990 is the Simplified Chinese variant of
[Resource Han Rounded](https://github.com/CyanoHao/Resource-Han-Rounded).
Only the unmodified Medium and Bold static TrueType files are bundled.
Their Qt family name is `Resource Han Rounded CN`; their styles and original
weights are `Medium` (500) and `Bold` (700).

- [Official release](https://github.com/CyanoHao/Resource-Han-Rounded/releases/tag/v0.990)
- [Official CN archive](https://github.com/CyanoHao/Resource-Han-Rounded/releases/download/v0.990/RHR-CN-0.990.7z)
- [Upstream OFL license](https://github.com/CyanoHao/Resource-Han-Rounded/blob/be90fee7a031c1297da5a260ccfb91756088d51c/OFL-License.txt)

The font files are distributed under SIL Open Font License 1.1. The original
copyright notice and full license accompany them in `OFL-License.txt`.
No upstream source code or build scripts are included.

SHA-256 checksums of the original files:

| File | SHA-256 |
| --- | --- |
| `ResourceHanRoundedCN-Medium.ttf` | `b2ec1727fbc04b70255db6cb71be0eca3b7a7167ef11655059c5576cc920143f` |
| `ResourceHanRoundedCN-Bold.ttf` | `f713907a21a10701cd68a7ce3e345ccdce46c789e1809d65ace54e095d7107c3` |
| `OFL-License.txt` | `586a072c53a12f6e4389f0eb6034f9780afcb9f0a49558e9ed299664ab1107d8` |
| Source archive `RHR-CN-0.990.7z` (not bundled) | `e7005f7b4a7a0b8352d32c4a1358ff47564eb73be7fdb2db00d9f792755e9dc7` |
