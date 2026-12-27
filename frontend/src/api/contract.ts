/**
 * Response parsers checked against the control plane's own OpenAPI document.
 *
 * `schema.d.ts` and `openapi.json` come from the same `npm run api:generate`,
 * so the schema a body is checked against at runtime is the one its static
 * type was generated from. Every route the SPA reads declares a
 * `response_model`, so a body the backend sends conforms unless the two have
 * drifted, and drift surfaces as an `ApiResponseValidationError` at the call
 * rather than as a wrong shape deep inside a page.
 *
 * The check covers what the types promise: JSON types, required properties,
 * enums, constants, nullability, arrays, maps and references. It ignores
 * string formats, lengths, patterns and numeric bounds, which the types do not
 * carry, and it accepts properties the schema does not name, so a backend that
 * adds a field ahead of the SPA keeps working.
 */

import type { ResponseParseFunction } from '@webbpulse/api-client';

import { components as contractComponents } from './openapi.json';
import type { components } from './schema';

/** Every response and request body the contract names. */
type Schemas = components['schemas'];

/** The name of a schema under `components.schemas`. */
export type SchemaName = keyof Schemas;

/** The prefix a local `$ref` carries before the schema name. */
const REF_PREFIX = '#/components/schemas/';

/** The schemas from the OpenAPI document, untyped until each node is read. */
const CONTRACT_SCHEMAS: unknown = contractComponents.schemas;

/**
 * Thrown by a parser when a body does not match its schema. The message names
 * the schema and the path of the first mismatch, never a value, so nothing
 * from the body reaches a log through it.
 */
export class ContractMismatchError extends Error {
  /** The schema the body was checked against. */
  readonly schema: string;

  /** Where in the body the first mismatch is, such as `$.items[2].status`. */
  readonly path: string;

  /**
   * @param schema - The schema the body was checked against.
   * @param path - Where the first mismatch is.
   * @param expected - What the schema wanted there.
   */
  constructor(schema: string, path: string, expected: string) {
    super(
      `${schema} response does not match the contract at ${path}: expected ${expected}.`
    );
    this.name = 'ContractMismatchError';
    this.schema = schema;
    this.path = path;
  }
}

/**
 * Whether a value is a plain JSON object.
 *
 * @param value - Any value.
 * @returns True for a non-null, non-array object.
 */
export function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

/**
 * A schema node's keyword, or undefined when the node is not an object.
 *
 * @param node - A schema node.
 * @param keyword - The keyword to read.
 * @returns The keyword's value.
 */
function keyword(node: unknown, keyword: string): unknown {
  return isRecord(node) ? node[keyword] : undefined;
}

/**
 * The named schema from the document.
 *
 * @param name - The schema name.
 * @returns The schema node.
 * @throws Error when the document has no such schema, which means the
 *   generated files are out of step with each other.
 */
function namedSchema(name: string): unknown {
  const node = keyword(CONTRACT_SCHEMAS, name);
  if (node === undefined) {
    throw new Error(`The OpenAPI document has no schema named ${name}.`);
  }
  return node;
}

/** A mismatch found while walking a body: where, and what was wanted. */
interface Mismatch {
  path: string;
  expected: string;
}

/**
 * Whether a value has one JSON Schema `type`.
 *
 * @param type - The type name.
 * @param value - The value.
 * @returns True when the value is of that type.
 */
function hasType(type: unknown, value: unknown): boolean {
  switch (type) {
    case 'null':
      return value === null;
    case 'string':
      return typeof value === 'string';
    case 'boolean':
      return typeof value === 'boolean';
    case 'integer':
      return typeof value === 'number' && Number.isInteger(value);
    case 'number':
      return typeof value === 'number' && Number.isFinite(value);
    case 'array':
      return Array.isArray(value);
    case 'object':
      return isRecord(value);
    default:
      return true;
  }
}

/**
 * The first mismatch among a list of subschemas a value must all satisfy.
 *
 * @param nodes - The subschemas.
 * @param value - The value.
 * @param path - The value's path.
 * @returns The first mismatch, or null.
 */
function firstMismatch(
  nodes: readonly unknown[],
  value: unknown,
  path: string
): Mismatch | null {
  for (const node of nodes) {
    const found = mismatch(node, value, path);
    if (found !== null) {
      return found;
    }
  }
  return null;
}

/**
 * The first mismatch in an object's properties: a missing required one, a
 * present one of the wrong shape, or a map value of the wrong shape.
 *
 * @param node - The object schema.
 * @param value - The object.
 * @param path - The object's path.
 * @returns The first mismatch, or null.
 */
function objectMismatch(
  node: unknown,
  value: Record<string, unknown>,
  path: string
): Mismatch | null {
  const required = keyword(node, 'required');
  if (Array.isArray(required)) {
    for (const name of required) {
      if (typeof name === 'string' && !(name in value)) {
        return { path: `${path}.${name}`, expected: 'a value' };
      }
    }
  }
  const properties = keyword(node, 'properties');
  const named = isRecord(properties) ? properties : {};
  for (const [name, child] of Object.entries(named)) {
    if (name in value) {
      const found = mismatch(child, value[name], `${path}.${name}`);
      if (found !== null) {
        return found;
      }
    }
  }
  const additional = keyword(node, 'additionalProperties');
  if (isRecord(additional)) {
    for (const [name, child] of Object.entries(value)) {
      if (!(name in named)) {
        const found = mismatch(additional, child, `${path}.${name}`);
        if (found !== null) {
          return found;
        }
      }
    }
  }
  return null;
}

/**
 * The first place a value departs from a schema node, or null when it fits.
 *
 * @param node - The schema node.
 * @param value - The value.
 * @param path - The value's path, for the error.
 * @returns The first mismatch, or null.
 */
function mismatch(
  node: unknown,
  value: unknown,
  path: string
): Mismatch | null {
  const ref = keyword(node, '$ref');
  if (typeof ref === 'string') {
    return mismatch(namedSchema(ref.slice(REF_PREFIX.length)), value, path);
  }
  const allOf = keyword(node, 'allOf');
  if (Array.isArray(allOf)) {
    const found = firstMismatch(allOf, value, path);
    if (found !== null) {
      return found;
    }
  }
  for (const choice of ['anyOf', 'oneOf']) {
    const branches = keyword(node, choice);
    if (
      Array.isArray(branches) &&
      !branches.some((branch) => mismatch(branch, value, path) === null)
    ) {
      return { path, expected: `one of the ${choice} branches` };
    }
  }
  if (isRecord(node) && 'const' in node && node['const'] !== value) {
    return { path, expected: JSON.stringify(node['const']) };
  }
  const allowed = keyword(node, 'enum');
  if (Array.isArray(allowed) && !allowed.includes(value)) {
    return { path, expected: `one of ${JSON.stringify(allowed)}` };
  }
  const type = keyword(node, 'type');
  const types: readonly unknown[] = Array.isArray(type)
    ? type
    : type === undefined
      ? []
      : [type];
  if (types.length > 0 && !types.some((each) => hasType(each, value))) {
    return { path, expected: types.map(String).join(' or ') };
  }
  if (Array.isArray(value)) {
    const items = keyword(node, 'items');
    if (items !== undefined) {
      for (const [index, item] of value.entries()) {
        const found = mismatch(items, item, `${path}[${String(index)}]`);
        if (found !== null) {
          return found;
        }
      }
    }
    return null;
  }
  if (isRecord(value)) {
    return objectMismatch(node, value, path);
  }
  return null;
}

/**
 * Asserts that a value conforms to a named contract schema.
 *
 * @param name - The schema name.
 * @param value - The untyped value, typically a decoded response body.
 * @throws {@link ContractMismatchError} at the first mismatch.
 */
export function assertContract<K extends SchemaName>(
  name: K,
  value: unknown
): asserts value is Schemas[K] {
  const found = mismatch(namedSchema(name), value, '$');
  if (found !== null) {
    throw new ContractMismatchError(name, found.path, found.expected);
  }
}

/**
 * A parser for one contract schema, for the `parse` option of an api-client
 * request or of `usePolledQuery`.
 *
 * @param name - The schema the body must conform to.
 * @returns A parse function that returns the body typed by its schema, or
 *   throws {@link ContractMismatchError}.
 */
export function contract<K extends SchemaName>(
  name: K
): ResponseParseFunction<Schemas[K]> {
  return (value: unknown): Schemas[K] => {
    assertContract(name, value);
    return value;
  };
}

/**
 * Parses a text body, such as the audit trail's CSV export.
 *
 * @param value - The decoded body.
 * @returns The body as a string.
 * @throws TypeError when the body is not text.
 */
export function parseText(value: unknown): string {
  if (typeof value !== 'string') {
    throw new TypeError('Expected a text response body.');
  }
  return value;
}
