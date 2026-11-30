/**
 * Gallery Browser (Tailwind edition) — Tailwind config (tailwind.config.js)
 *
 * Program  : Gallery Browser (Tailwind edition) — portable gallery file browser
 * Author   : cyntachs
 * Summary  : Palette, custom animation, and content scan paths for the UI build.
 * Requires : Node.js + Tailwind CSS 3.4+ (devDependencies, see package.json)
 *
 * The palette and the one custom animation (the "folder preview pending"
 * pulse) port over from the old hand-written styles.css; everything else
 * in the UI is plain Tailwind utilities in index.html and the js/ modules.
 */
module.exports = {
  content: [
    "./src/webui/index.html",
    "./src/webui/js/**/*.js",
  ],
  theme: {
    extend: {
      colors: {
        ink: "#0e1013",    // page background
        panel: "#161a20",  // header / card / dialog background
        panel2: "#1d232c", // inputs, buttons, raised bits
        mist: "#e8ecf1",   // main text
        dim: "#8b96a5",    // secondary text
        acc: "#5aa9ff",    // accent (focus, active, brand dot)
        line: "#262d38",   // borders
      },
      keyframes: {
        fpvpulse: {
          "0%, 100%": { opacity: ".5", transform: "scale(1)" },
          "50%": { opacity: "1", transform: "scale(1.18)" },
        },
      },
      animation: {
        fpvpulse: "fpvpulse 1.3s ease-in-out infinite",
      },
    },
  },
  plugins: [],
};
