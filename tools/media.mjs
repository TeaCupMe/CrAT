// Check the source tree, not Vite's generated dist or ignored local caches.
import { execFileSync } from "node:child_process";
import { readFileSync, writeFileSync } from "node:fs";
import { fileURLToPath } from "node:url";

const cwd = fileURLToPath(new URL("../", import.meta.url));
const paths = execFileSync("git", ["ls-files", "-z", "--cached", "--others", "--exclude-standard"], {
  cwd,
  encoding: "utf8",
}).split("\0").filter(Boolean);
const media = /\.(?:avif|bmp|gif|ico|jpe?g|png|svgz?|tiff?|webp|heic|pdf|eps|ai|psd|fig|pptx?|odp|otf|ttf|woff2?|aac|flac|m4a|mp3|ogg|wav|avi|m4v|mov|mp4|webm)$/i;
const misplaced = paths.filter((p) => media.test(p) && !p.startsWith("media/"));
if (misplaced.length) {
  throw Error("Перенесите медиафайлы в media/\n" + misplaced.join("\n"));
}

const manifest = new URL("../media/MANIFEST.txt", import.meta.url);
const entries = paths.filter((p) => p.startsWith("media/")).map((p) => p.slice(6)).sort();
const expected = entries.join("\n") + "\n";
if (process.argv.includes("--write")) writeFileSync(manifest, expected);
if (readFileSync(manifest, "utf8").replaceAll("\r\n", "\n") !== expected) {
  throw Error("Обновите media/MANIFEST.txt через node tools/media.mjs --write");
}
console.log("Проверен каталог media/ (" + entries.length + " файлов)");
