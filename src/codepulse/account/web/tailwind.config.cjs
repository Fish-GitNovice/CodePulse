// Match the user's codepulse (2).html Play CDN configuration.
module.exports = {
  content: ["./src/codepulse/account/web/*.{html,js}"],
  darkMode: "class",
  theme: {
    extend: {
      fontFamily: {
        sans: ['"Google Sans Code"', '"Inter"', '"Noto Sans SC"', "-apple-system", "BlinkMacSystemFont", "sans-serif"],
        mono: ['"Google Sans Code"', '"JetBrains Mono"', "monospace"],
      },
    },
  },
};
