// Copies the version from package.json (managed by Changesets) into
// Cargo.toml, Cargo.lock and the root npm lockfile metadata.
// With --check it only reports a mismatch.
import { readFileSync, writeFileSync } from "node:fs";

const check = process.argv.includes("--check");
const { version, name } = JSON.parse(readFileSync("package.json", "utf8"));
if (name !== "proxemby" || !/^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$/.test(version)) {
  throw new Error("Invalid release package/version");
}

const files = [
  // The first `version` line in Cargo.toml belongs to [package].
  { path: "Cargo.toml", pattern: /^(version = ")[^"]*(")/m },
  { path: "Cargo.lock", pattern: /(\[\[package\]\]\nname = "proxemby"\nversion = ")[^"]*(")/ },
];

let mismatched = false;
for (const { path, pattern } of files) {
  const text = readFileSync(path, "utf8");
  if (!pattern.test(text)) {
    console.error(`${path}: proxemby version not found`);
    process.exit(1);
  }
  const updated = text.replace(pattern, (_, before, after) => `${before}${version}${after}`);
  if (updated === text) {
    continue;
  }
  if (check) {
    console.error(`${path}: version does not match package.json (${version}); run node scripts/sync-version.mjs`);
    mismatched = true;
  } else {
    writeFileSync(path, updated);
    console.log(`${path}: set version to ${version}`);
  }
}
const npmLock = JSON.parse(readFileSync("package-lock.json", "utf8"));
if (npmLock.name !== name || npmLock.packages?.[""]?.name !== name) {
  throw new Error("Unexpected npm lockfile");
}
if (npmLock.version !== version || npmLock.packages[""].version !== version) {
  if (check) {
    console.error(`package-lock.json: root version does not match package.json (${version})`);
    mismatched = true;
  } else {
    npmLock.version = version;
    npmLock.packages[""].version = version;
    writeFileSync("package-lock.json", JSON.stringify(npmLock, null, 2) + "\n");
    console.log(`package-lock.json: set root version to ${version}`);
  }
}
process.exit(mismatched ? 1 : 0);
