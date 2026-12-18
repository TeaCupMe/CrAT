import type { CSSProperties } from "react";
import colors from "../../../media/guide/colors.json";
import lightLogo from "../../../media/brand/crat-logo-on-light.svg";
import darkLogo from "../../../media/brand/crat-logo-on-dark.svg";
import lightMark from "../../../media/brand/crat-mark-on-light.svg";
import darkMark from "../../../media/brand/crat-mark-on-dark.svg";

export type Theme = keyof typeof colors;

export function preferredTheme(): Theme {
  const saved = localStorage.getItem("crat-theme");
  if (saved === "light" || saved === "dark") return saved;
  return matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
}

export function themeProps(theme: Theme) {
  const palette = colors[theme];
  const style: CSSProperties & Record<`--${string}`, string> = {
    colorScheme: theme,
    "--bg": palette.background,
    "--paper": palette.surface,
    "--fg": palette.text,
    "--muted": palette.textSecondary,
    "--line": palette.border,
    "--accent": palette.accent,
    "--on-accent": palette.accentForeground,
    "--focus": palette.focus,
    "--green": palette.success,
    "--warning": palette.warning,
    // In the dark theme the original error tone falls below 4.5:1 on cards.
    "--red": theme === "dark"
      ? `color-mix(in srgb, ${palette.error} 70%, var(--fg))`
      : palette.error,
    "--link": theme === "dark" ? palette.accent : palette.focus,
    "--pale": theme === "dark" ? palette.background : "color-mix(in srgb, var(--accent) 20%, var(--paper))",
  };
  return { "data-theme": theme, style };
}

export function Logo({ theme, compact = false }: { theme: Theme; compact?: boolean }) {
  return (
    <picture className="crat-logo">
      {compact && <source media="(max-width: 620px)" srcSet={theme === "dark" ? darkMark : lightMark} />}
      <img alt="CrAT" src={theme === "dark" ? darkLogo : lightLogo} />
    </picture>
  );
}
