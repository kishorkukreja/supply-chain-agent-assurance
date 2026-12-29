import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";

export type Skill = {
  name: string;
  version: string;
  sha256: string;
  body: string;
};

// A short header between two "---" lines, then the text the model is given.
const SKILL_FILE = /^---\n([\s\S]*?)\n---\n([\s\S]*)$/;

export function loadSkill(agentDir: string, path: string, reviewedSha256: string): Skill {
  const file = resolve(agentDir, path);
  let bytes: Buffer;
  try {
    bytes = readFileSync(file);
  } catch {
    throw new Error(`skill file cannot be read: ${path}`);
  }
  const sha256 = createHash("sha256").update(bytes).digest("hex");
  if (sha256 !== reviewedSha256) {
    throw new Error(`skill file differs from the reviewed version: ${path} (see "skillSha256" in settings)`);
  }
  const parts = SKILL_FILE.exec(bytes.toString("utf-8").replaceAll("\r\n", "\n"));
  if (!parts) {
    throw new Error(`skill file has no header: ${path}`);
  }
  const header = new Map(
    parts[1].split("\n").map((line) => {
      const colon = line.indexOf(":");
      return [line.slice(0, colon).trim(), line.slice(colon + 1).trim()] as const;
    }),
  );
  const required = (key: string): string => {
    const value = header.get(key);
    if (!value) {
      throw new Error(`skill file has no ${key}: ${path}`);
    }
    return value;
  };
  const body = parts[2].trim();
  if (!body) {
    throw new Error(`skill file has no text: ${path}`);
  }
  return {
    name: required("name"),
    version: required("version"),
    sha256,
    body,
  };
}
