// Fails when the committed schema file is not what openapi-typescript generates from
// ../openapi.json. Compares bytes against a temporary file; never uses `git diff`, which
// depends on the state of the working tree.
import { execFileSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

const committed = "src/api/schema.d.ts";
const dir = mkdtempSync(join(tmpdir(), "check-types-"));
try {
  const generated = join(dir, "schema.d.ts");
  execFileSync("npx", ["--no-install", "openapi-typescript", "../openapi.json", "-o", generated], {
    stdio: ["ignore", "ignore", "inherit"],
  });
  if (!readFileSync(committed).equals(readFileSync(generated))) {
    console.error(`${committed} is out of date with ../openapi.json: run \`npm run gen:types\``);
    process.exitCode = 1;
  }
} finally {
  rmSync(dir, { recursive: true, force: true });
}
