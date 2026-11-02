# Browser sign-in assets

The visual reference is the user-provided `codepulse (2).html`. Keep its card,
typography, spacing and animation curves when editing. The background and sound
controls were subsequently removed at the user's request; only theme controls remain.

The desktop entry defaults to `data-motion="full"`, as explicitly requested by
the user. Both CSS and JavaScript honor this page policy: an OS-level reduced
motion preference must not silently disable the design. Append `&motion=system`
to the authorize URL to follow that preference, or `&motion=reduce` to opt out on
this page. No Windows or browser setting is changed. Mouse hover capability,
rather than a viewport width cutoff, determines whether the card tilts.

- `authorize.html`: server-rendered markup and JSON bootstrap configuration.
- `auth.css`: the reference's visual rules and keyframes.
- `auth-effects.js`: Canvas/WebGL, pointer lighting, themes and input effects.
- `auth.js`: real authentication, validation, transitions and API interactions.
- `auth-integration.css`: integration states, accessibility and small-screen fixes.
- `utilities.css`: checked-in Tailwind CSS 3.4.17 output; no runtime CDN.

Rebuild utilities from the repository root after changing utility class names:

```powershell
npx --yes tailwindcss@3.4.17 -c src/codepulse/account/web/tailwind.config.cjs -i src/codepulse/account/web/tailwind.input.css -o src/codepulse/account/web/utilities.css --minify
```

`fonts.css` and `fonts/*.woff2` contain local subsets of Inter, Noto Sans SC and
JetBrains Mono from Google Fonts. Each family is distributed under the SIL Open
Font License; the respective OFL texts are included in `fonts/`. Only the required
Unicode subsets are loaded by the browser. The older TTF assets remain compatible
with existing asset URLs but are not used by this design.

Passwords, password hashes and session authorization belong to the Python service.
The account dropdown keeps at most five display profiles (UID, nickname, email,
username) in localStorage when remembered, or sessionStorage otherwise. This is
an identifier picker, never a saved password or authorization credential. Selecting
another profile always requires its password; the app then uses a fresh verifier-bound ticket.
Registration uses username, email and password. Neither phone nor email verification codes are used. Email ownership is not verified, and email alone cannot authorize a password reset.
