/**
 * Copyright (c) 2026-present Arribada Initiative and contributors
 * SPDX-License-Identifier: AGPL-3.0-only
 * See the LICENSE file for details.
 *
 * A refused project name is explained, never answered with "Something went wrong".
 *
 * The reported defect (2026-12-08): renaming STUG gave four 400s in a row, each shown as
 * "Something went wrong", because the server's PROJECT_NAME_CANNOT_CONTAIN_SPECIAL_CHARACTERS
 * was not one of the two codes the settings form knew. The names below are the ones replayed
 * against the live serializer that day, refused AND accepted: a rule that refuses everything
 * would pass half of this file and fail the other half.
 *
 * The list of characters is a copy of the server's, so the first test reads the model it was
 * copied from: an upstream change to the pattern fails here rather than in front of a person.
 */
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";
import {
  PROJECT_NAME_FORBIDDEN_CHARACTERS,
  describeProjectSaveError,
  forbiddenCharactersIn,
  validateProjectName,
} from "./project-name-rule";

const read = (relative: string): string => readFileSync(fileURLToPath(new URL(relative, import.meta.url)), "utf8");

// The real sentences, with the one placeholder filled the way the ICU formatter fills it.
const sentence = (locale: "en" | "fr", key: string): string => {
  const source = read(`../../../../../packages/i18n/src/locales/${locale}/translations.ts`);
  const match = new RegExp(`\\n\\s*${key}:\\s*"([^"]*)"`).exec(source);
  if (!match) throw new Error(`${key} is missing from ${locale}`);
  return match[1];
};
const translator =
  (locale: "en" | "fr") =>
  (key: string, params?: Record<string, unknown>): string =>
    sentence(locale, key).replace(/\{(\w+)\}/g, (_, name: string) => String(params?.[name]));
const t = translator("en");

describe("the list of refused characters", () => {
  it("is the character class of the server's pattern, character for character", () => {
    const model = read("../../../../api/plane/db/models/project.py");
    const pattern = /FORBIDDEN_IDENTIFIER_CHARS_PATTERN = r"\^\.\*\[(.+?)\]\.\*\$"/.exec(model);
    expect(pattern?.[1]).toBe(PROJECT_NAME_FORBIDDEN_CHARACTERS);
  });
});

describe("a name typed in the form", () => {
  it.each([
    ["Sea Turtle Tag - GPS", ["-"]],
    ["Sea Turtle Tag (GPS)", ["(", ")"]],
    ["Sea-turtle GPS tag", ["-"]],
    ["Sea Turtle Tag GPS v4.2", ["."]],
    ["Sea Turtle Tag GPS & Argos", ["&"]],
    ["Sea Turtle Tag GPS + Argos", ["+"]],
    ["Tortue GPS: v2", [":"]],
    ["LinkIt V4.2 (Argos) - test", [".", "(", ")", "-"]],
  ])("%s is refused, naming %j", (name, characters) => {
    expect(forbiddenCharactersIn(name)).toEqual(characters);
    const message = validateProjectName(name, t);
    expect(message).not.toBe(true);
    for (const c of characters) expect(message).toContain(`“${c}”`);
    expect(message).toMatch(/^A project name cannot contain /);
  });

  it.each(["Sea Turtle Tag GPS", "Sea Turtle Tag GPS/Argos", "Tag tortue GPS – Argos", "Tag tortue GPS é", "STUG_2"])(
    "%s is accepted, as the server accepts it",
    (name) => {
      expect(forbiddenCharactersIn(name)).toEqual([]);
      expect(validateProjectName(name, t)).toBe(true);
    }
  );

  it("names a character once even when the name repeats it", () => {
    expect(forbiddenCharactersIn("A-B-C")).toEqual(["-"]);
  });

  it("is said in French too, with the characters in it", () => {
    expect(validateProjectName("Tortue (GPS)", translator("fr"))).toBe(
      "Un nom de projet ne peut pas contenir “(” “)”. Les lettres, chiffres, espaces, « / » et « – » sont acceptés."
    );
  });
});

describe("the server's refusal", () => {
  it("of the STUG rename is a sentence on the name field, not 'Something went wrong'", () => {
    const refusals = describeProjectSaveError(
      { name: ["PROJECT_NAME_CANNOT_CONTAIN_SPECIAL_CHARACTERS"] },
      { name: "Sea Turtle Tag - GPS" },
      t
    );
    expect(refusals).toEqual([
      {
        field: "name",
        message: "A project name cannot contain “-”. Letters, numbers, spaces, “/” and “–” are fine.",
      },
    ]);
  });

  it("names every refused character when the submitted name holds none the list knows", () => {
    const [refusal] = describeProjectSaveError(
      { name: ["PROJECT_NAME_CANNOT_CONTAIN_SPECIAL_CHARACTERS"] },
      { name: "Plain" },
      t
    );
    for (const c of PROJECT_NAME_FORBIDDEN_CHARACTERS) expect(refusal.message).toContain(`“${c}”`);
  });

  it("keeps the two codes the form already knew", () => {
    expect(
      describeProjectSaveError(
        { name: ["PROJECT_NAME_ALREADY_EXIST"], identifier: ["PROJECT_IDENTIFIER_ALREADY_EXIST"] },
        { name: "Doppler" },
        t
      )
    ).toEqual([
      { field: "name", message: "The project name is already taken." },
      { field: "identifier", message: "The project identifier is already taken." },
    ]);
  });

  it("explains an identifier refused for its characters", () => {
    expect(
      describeProjectSaveError({ identifier: ["PROJECT_IDENTIFIER_CANNOT_CONTAIN_SPECIAL_CHARACTERS"] }, {}, t)
    ).toEqual([{ field: "identifier", message: "Only Alphanumeric & Non-latin characters are allowed." }]);
  });

  it("passes on what the server said in words: a field message, an error, a detail", () => {
    expect(
      describeProjectSaveError(
        {
          identifier: ["Ensure this field has no more than 12 characters."],
          error: "Archived projects cannot be updated",
          detail: "You do not have permission to perform this action.",
        },
        {},
        t
      )
    ).toEqual([
      { field: "identifier", message: "Ensure this field has no more than 12 characters." },
      { field: null, message: "Archived projects cannot be updated" },
      { field: null, message: "You do not have permission to perform this action." },
    ]);
  });

  it.each([
    ["nothing at all (the request never got an answer)", undefined],
    ["an HTML page from the proxy", "<html>502 Bad Gateway</html>"],
    ["a code it does not know", { name: ["PROJECT_NAME_SOMETHING_NEW"], error: "identifier_taken" }],
  ])("falls back to 'Something went wrong' for %s", (_, body) => {
    expect(describeProjectSaveError(body, { name: "x" }, t)).toEqual([
      { field: null, message: "Something went wrong" },
    ]);
  });
});
