/** @type {import('tailwindcss').Config} */
// Tailwind build config — replaces the `tailwind.config = {...}` object that
// used to live in an inline <script> in polls/templates/polls/base.html when
// the app ran on the Play CDN. The class inventory must match: content scans
// every template, the small JS files that toggle utility classes, AND
// polls/templatetags/poll_extras.py, which builds alert CSS class strings in
// Python (message_alert) — without it, the first class used ONLY there would
// be silently missing from the compiled stylesheet.
module.exports = {
  content: [
    "polls/templates/**/*.html",
    "templates/**/*.html",
    "static/js/*.js",
    "polls/templatetags/*.py",
  ],
  theme: {
    extend: {
      fontFamily: {
        sans: ['Inter', 'system-ui', 'sans-serif'],
        display: ['Sora', 'Inter', 'system-ui', 'sans-serif'],
      },
      colors: {
        brand: {
          50:  '#0a1d38',
          100: '#0f2a4f',
          200: '#1e3a66',
          300: '#2563eb',
          400: '#3b82f6',
          500: '#60a5fa',
          600: '#60a5fa',
          700: '#93c5fd',
          800: '#bfdbfe',
          900: '#dbeafe',
        },
        ink: {
          50:  '#070c1a',
          100: '#0d1526',
          200: '#18233c',
          300: '#243352',
          400: '#7d8fb0',
          500: '#9db0cd',
          600: '#b8c7de',
          700: '#cdd9ea',
          800: '#e2e9f4',
          900: '#f1f5fb',
        },
      },
      boxShadow: {
        card: '0 18px 46px -18px rgb(2 6 23 / 0.9)',
        'card-hover': '0 30px 60px -22px rgb(37 99 235 / 0.5)',
      },
    },
  },
  plugins: [],
};
