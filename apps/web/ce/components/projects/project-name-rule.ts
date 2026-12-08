/**
 * Copyright (c) 2026-present Arribada Initiative and contributors
 * SPDX-License-Identifier: AGPL-3.0-only
 * See the LICENSE file for details.
 *
 * What the server refuses in a project's name, said in words.
 *
 * Plane refuses a project name holding any character of
 * `Project.FORBIDDEN_IDENTIFIER_CHARS_PATTERN` (apps/api/plane/db/models/project.py), with the
 * code PROJECT_NAME_CANNOT_CONTAIN_SPECIAL_CHARACTERS. The settings form and the create modal
 * knew only the two "already taken" codes, so renaming a project to "Sea Turtle Tag - GPS"
 * answered "Something went wrong" — four times in a row on STUG on 2026-12-08 — and the
 * template clone showed the bare code. The rule is kept (Geoffrey, 2026-12-08); this file says
 * it before the request, as the field's `validate`, and after it, naming the characters at
 * fault.
 */

type TTranslate = (key: string, params?: Record<string, unknown>) => string;

/** The server pattern's character class, in its order. The test pins it to the model. */
export const PROJECT_NAME_FORBIDDEN_CHARACTERS = "&+,:;$^}{*=?@#|'<>.()%!-";

/** The forbidden characters a name holds, each once, in the order they first appear. */
export function forbiddenCharactersIn(name: string): string[] {
  const found: string[] = [];
  for (const char of name) {
    if (PROJECT_NAME_FORBIDDEN_CHARACTERS.includes(char) && !found.includes(char)) found.push(char);
  }
  return found;
}

/** The sentence for a refused name, naming the characters that caused it. */
export function forbiddenCharactersMessage(name: string | undefined, t: TTranslate): string {
  const found = forbiddenCharactersIn(name ?? "");
  // Empty only if the server's pattern moved away from the list above: name the whole list then,
  // rather than a sentence that blames nothing.
  const characters = (found.length > 0 ? found : [...PROJECT_NAME_FORBIDDEN_CHARACTERS]).map((c) => `“${c}”`).join(" ");
  return t("project_name_forbidden_characters", { characters });
}

/** react-hook-form `validate` for a project name field: refused before the request is sent. */
export function validateProjectName(name: string | undefined, t: TTranslate): true | string {
  return forbiddenCharactersIn(name ?? "").length === 0 || forbiddenCharactersMessage(name, t);
}

export type TProjectSaveError = { field: "name" | "identifier" | null; message: string };

const asList = (value: unknown): string[] =>
  Array.isArray(value) ? value.map(String) : typeof value === "string" ? [value] : [];

// A word with no space is a code the server did not explain; it is not a sentence for a person.
const isCode = (text: string) => /^[A-Za-z0-9_]+$/.test(text);

/**
 * The server's refusal of a project create or update, as sentences a person can act on, each
 * tied to the field it is about. `submitted` is what was sent, so a refused name can name its
 * characters. Never empty: an answer this does not recognise reads "Something went wrong".
 */
export function describeProjectSaveError(
  errorData: unknown,
  submitted: { name?: string },
  t: TTranslate
): TProjectSaveError[] {
  const out: TProjectSaveError[] = [];
  if (errorData !== null && typeof errorData === "object") {
    const data = errorData as Record<string, unknown>;
    for (const text of asList(data.name)) {
      if (text === "PROJECT_NAME_ALREADY_EXIST") out.push({ field: "name", message: t("project_name_already_taken") });
      else if (text === "PROJECT_NAME_CANNOT_CONTAIN_SPECIAL_CHARACTERS")
        out.push({ field: "name", message: forbiddenCharactersMessage(submitted.name, t) });
      else if (!isCode(text)) out.push({ field: "name", message: text });
    }
    for (const text of asList(data.identifier)) {
      if (text === "PROJECT_IDENTIFIER_ALREADY_EXIST")
        out.push({ field: "identifier", message: t("project_identifier_already_taken") });
      else if (text === "PROJECT_IDENTIFIER_CANNOT_CONTAIN_SPECIAL_CHARACTERS")
        out.push({ field: "identifier", message: t("project_id_allowed_char") });
      else if (!isCode(text)) out.push({ field: "identifier", message: text });
    }
    // `error` is the fork's and the project views' spelling, `detail` DRF's (a 403, a 404).
    for (const text of [...asList(data.error), ...asList(data.detail)]) {
      if (!isCode(text)) out.push({ field: null, message: text });
    }
  }
  return out.length > 0 ? out : [{ field: null, message: t("something_went_wrong") }];
}
