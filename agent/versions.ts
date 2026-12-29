// What a review ran with, saved when it starts.
import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";

export type Versions = {
  code_commit: string;
  prompt_sha256: string;
  skill_version: string;
  skill_sha256: string;
  models: Record<string, string>;
  roles: Record<string, { skill_version: string; skill_sha256: string; prompt_sha256: string }>;
  settings_sha256: string;
};

export function sha256(data: string | Buffer): string {
  return createHash("sha256").update(data).digest("hex");
}

/** The commit of the running code, marked when files are changed, or "unknown". */
export function codeCommit(codeDir: string): string {
  const git = (...args: string[]): string =>
    execFileSync("git", ["--no-optional-locks", "-C", codeDir, ...args], {
      encoding: "utf-8",
      stdio: ["ignore", "pipe", "ignore"],
      timeout: 10_000,
    }).trim();
  try {
    const commit = git("rev-parse", "HEAD");
    return git("status", "--porcelain") === "" ? commit : `${commit}-changed`;
  } catch {
    return "unknown";
  }
}

export function flatVersions(versions: Versions): Record<string, string> {
  const { models, roles, ...rest } = versions;
  return Object.fromEntries([
    ...Object.entries(rest).map(([key, value]) => [`versions.${key}`, value]),
    ...Object.entries(models).map(([role, model]) => [`versions.models.${role}`, model]),
    ...Object.entries(roles).flatMap(([role, entry]) =>
      Object.entries(entry).map(([key, value]) => [`versions.roles.${role}.${key}`, value])
    ),
  ]);
}
