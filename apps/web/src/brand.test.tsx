import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { Logo, themeProps } from "./brand";
import { Icon, type IconName } from "./staff/ui";
import colors from "../../../media/guide/colors.json";

describe("CrAT media in the panel", () => {
  it.each(["light", "dark"] as const)("pairs the %s theme with its logo, mark and ink", (theme) => {
    const html = renderToStaticMarkup(<Logo theme={theme} compact />);
    expect(html).toContain(`crat-logo-on-${theme}.svg`);
    expect(html).toContain(`crat-mark-on-${theme}.svg`);
    expect(html).toContain('alt="CrAT"');
    const style = themeProps(theme).style;
    const palette = colors[theme];
    expect(style["--accent"]).toBe(palette.accent);
    expect(style["--on-accent"]).toBe(palette.accentForeground);
    expect(style["--link"]).toBe(theme === "dark" ? palette.accent : palette.focus);
    expect(style["--focus"]).toBe(palette.focus);
    expect(style["--red"]).toContain(palette.error);
  });

  it("renders every media icon as a decorative mask that inherits foreground color", () => {
    const icons = import.meta.glob("../../../media/icons/*.svg");
    expect(Object.keys(icons)).toHaveLength(22);
    for (const file of Object.keys(icons)) {
      const name = file.split("/").at(-1)!.replace(/\.svg$/, "") as IconName;
      const html = renderToStaticMarkup(<Icon name={name} />);
      expect(html).toContain("mask-image:");
      expect(html).toContain(`/icons/${name}.svg`);
      expect(html).toContain('aria-hidden="true"');
    }
  });
});
