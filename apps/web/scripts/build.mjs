import { cp, mkdir, readFile, rm, writeFile } from "node:fs/promises";
import { createHash } from "node:crypto";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const root = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const dist = resolve(root, "dist");
await rm(dist, { recursive: true, force: true });
await mkdir(dist, { recursive: true });

for (const name of ["index.html", "app.js", "styles.css"]) {
  await cp(resolve(root, "src", name), resolve(dist, name));
}

const hash = async (name) => createHash("sha256")
  .update(await readFile(resolve(root, "src", name)))
  .digest("hex")
  .slice(0, 12);

const indexPath = resolve(dist, "index.html");
const index = await readFile(indexPath, "utf8");
await writeFile(
  indexPath,
  index
    .replace('href="/styles.css"', `href="/styles.css?v=${await hash("styles.css")}"`)
    .replace('src="/app.js"', `src="/app.js?v=${await hash("app.js")}"`),
);
console.log(`Horizon web bundle built at ${dist}`);

