#!/usr/bin/env node
/**
 * TradingView capture harness.
 *
 * Turns one declarative scenario into immutable evidence under
 * docs/evidence/<slug>/. Wraps REA's capture-browser-scenario so the repo
 * needs no Playwright dependency of its own.
 *
 * Usage:
 *   node scripts/tv-capture/capture.mjs <scenario.json>
 *   node scripts/tv-capture/capture.mjs --all
 *
 * Exit codes: 0 captured, 1 capture failed, 2 bad scenario.
 */

import { spawnSync } from 'node:child_process';
import { readFileSync, writeFileSync, mkdirSync, existsSync, readdirSync } from 'node:fs';
import { dirname, join, resolve, relative } from 'node:path';
import { fileURLToPath } from 'node:url';

const HERE = dirname(fileURLToPath(import.meta.url));
const ROOT = resolve(HERE, '../..');
const SCENARIO_DIR = join(ROOT, 'docs/evidence/scenarios');
const EVIDENCE_DIR = join(ROOT, 'docs/evidence');

const CHROME = process.env.TV_CHROME || '/usr/bin/google-chrome';

function fail(message, hint) {
  console.error(JSON.stringify({ status: 'error', summary: message, next_actions: [hint] }, null, 2));
  process.exit(2);
}

function readJson(path) {
  try {
    return JSON.parse(readFileSync(path, 'utf8'));
  } catch (error) {
    fail(`cannot read ${relative(ROOT, path)}: ${error.message}`, 'Fix the JSON syntax and rerun.');
  }
}

/** Validate the narrow scenario contract, so a typo fails here and not in the browser. */
function validate(scenario, path) {
  const where = relative(ROOT, path);
  if (!scenario.slug) fail(`${where}: missing "slug"`, 'Add a slug matching ^[a-z0-9-]+$.');
  if (!/^[a-z0-9]+(?:-[a-z0-9]+)*$/.test(scenario.slug)) {
    fail(`${where}: slug "${scenario.slug}" must be lowercase words joined by dashes`, 'Rename the slug.');
  }
  if (!scenario.url || !/^https?:\/\//.test(scenario.url)) {
    fail(`${where}: "url" must be an absolute http(s) URL`, 'Set url to the page to open.');
  }
  const actions = scenario.actions ?? [];
  if (!Array.isArray(actions)) fail(`${where}: "actions" must be an array`, 'Set actions to [] for a passive load.');
  actions.forEach((action, index) => {
    if (!action.step_id) fail(`${where}: actions[${index}] missing step_id`, 'Give every step a unique step_id.');
    if (!action.action) fail(`${where}: actions[${index}] missing action`, 'Set action to a REA action kind.');
  });
  // REA requires at least one step; a passive load still has to settle the page.
  const effective = actions.length
    ? actions
    : [{ step_id: 'settle', action: 'wait_for', locator: { kind: 'css', selector: 'body' }, state: 'visible' }];
  return { ...scenario, actions: effective };
}

/** Map our scenario shape onto REA's capture contract. */
function toReaInput(scenario) {
  const capture = scenario.capture ?? {};
  const events = capture.events ?? ['console', 'page-errors', 'network'];
  const atEnd = ['url'];
  if (capture.screenshot) atEnd.push('screenshot');

  return {
    browser: { mode: 'launch', executable_path: CHROME, headless: capture.headless !== false },
    start_url: { url: scenario.url },
    environment: {
      viewport: {
        width: scenario.viewport?.width ?? 1440,
        height: scenario.viewport?.height ?? 900,
        device_scale_factor: 1,
      },
      locale: 'en-US',
      timezone: scenario.timezone ?? 'UTC',
      color_scheme: scenario.color_scheme ?? 'dark',
      reduced_motion: 'reduce',
      service_workers: 'block',
    },
    actions: scenario.actions.map((step) => step),
    capture: {
      at_end: atEnd,
      events,
      network: {
        request_body: capture.network?.request_body ?? false,
        response_body: capture.network?.response_body ?? false,
        header_values: capture.network?.header_values ?? false,
      },
      limits: {
        max_network_transactions: capture.max_transactions ?? 200,
        max_events: 4000,
      },
    },
  };
}

function capture(scenario, scenarioPath) {
  const outDir = join(EVIDENCE_DIR, scenario.slug);
  const evidencePath = join(outDir, 'evidence.json');
  const run = join(outDir, 'run.json');

  if (existsSync(evidencePath) && !process.env.TV_FORCE) {
    return {
      status: 'skipped',
      summary: `${scenario.slug} already captured; evidence is immutable`,
      next_actions: [
        `Set TV_FORCE=1 to re-capture, or change the slug to keep both runs.`,
        `Read ${relative(ROOT, evidencePath)}.`,
      ],
      artifacts: { evidence: relative(ROOT, evidencePath) },
    };
  }

  mkdirSync(outDir, { recursive: true });

  const reaInputPath = join(outDir, '.scenario.rea.json');
  writeFileSync(reaInputPath, JSON.stringify(toReaInput(scenario), null, 2));

  const started = Date.now();
  const result = spawnSync(
    'rea',
    ['capture-browser-scenario', reaInputPath, '--evidence_output', evidencePath, '--json'],
    { encoding: 'utf8', timeout: 240000, maxBuffer: 64 * 1024 * 1024 },
  );
  const elapsed = Date.now() - started;

  const record = {
    slug: scenario.slug,
    scenario: relative(ROOT, scenarioPath),
    started_at: new Date(started).toISOString(),
    elapsed_ms: elapsed,
    exit_code: result.status,
    stderr_tail: (result.stderr || '').trim().split('\n').slice(-8),
  };

  if (result.status !== 0) {
    // REA reports failures as a JSON envelope on stdout, not stderr.
    let detail = null;
    try {
      const parsed = JSON.parse(result.stdout);
      detail = { code: parsed.code, message: parsed.message, retryable: parsed.retryable };
    } catch {
      /* non-JSON failure: fall through to stderr */
    }
    record.error = detail;
    writeFileSync(run, JSON.stringify(record, null, 2));
    return {
      status: 'error',
      summary: `${scenario.slug}: ${detail?.code ?? `exit ${result.status}`}`,
      next_actions: [
        detail?.code === 'provider_timeout'
          ? 'Page exceeded REA\'s fixed 20s capture deadline. Shrink the step list, or trace code with analyze-web-bundle instead of a full page load.'
          : record.stderr_tail.at(-1) || 'Run the scenario by hand to see the error.',
        'If Chrome is missing, set TV_CHROME to an absolute browser path.',
        'If the page needs cookies or a login, add a storage entry to the scenario.',
      ],
      artifacts: { run: relative(ROOT, run), scenario: relative(ROOT, reaInputPath) },
      error: detail,
    };
  }

  let summary = null;
  try {
    const parsed = JSON.parse(result.stdout);
    summary = {
      evidence_id: parsed.evidence_id ?? null,
      url: parsed.normalized_result?.subject?.identity ?? null,
      network_transactions: parsed.normalized_result?.network?.transactions?.length ?? undefined,
    };
    record.evidence_id = summary.evidence_id;
  } catch {
    record.stdout_head = result.stdout.slice(0, 400);
  }

  writeFileSync(run, JSON.stringify(record, null, 2));
  writeNotesScaffold(scenario, outDir);

  return {
    status: 'success',
    summary: `${scenario.slug}: captured ${evidencePath.includes('evidence.json') ? 'evidence' : ''} in ${elapsed} ms`,
    next_actions: [
      `Fill docs/evidence/${scenario.slug}/notes.json from the capture.`,
      'Add follow-up scenarios that act on one element at a time.',
      'Then implement the phase against the recorded findings.',
    ],
    artifacts: {
      evidence: relative(ROOT, evidencePath),
      run: relative(ROOT, run),
      notes: relative(ROOT, join(outDir, 'notes.json')),
    },
    evidence: summary,
  };
}

function writeNotesScaffold(scenario, outDir) {
  const notesPath = join(outDir, 'notes.json');
  if (existsSync(notesPath)) return;
  const template = readJson(join(EVIDENCE_DIR, '_template.json'));
  const notes = {
    ...template,
    feature: scenario.slug,
    scenario: relative(ROOT, join(outDir, '.scenario.rea.json')),
  };
  writeFileSync(notesPath, JSON.stringify(notes, null, 2));
}

function main() {
  const args = process.argv.slice(2);
  let paths = [];

  if (args[0] === '--all') {
    paths = readdirSync(SCENARIO_DIR)
      .filter((name) => name.endsWith('.json'))
      .sort()
      .map((name) => join(SCENARIO_DIR, name));
  } else if (args[0]) {
    paths = [resolve(args[0])];
  } else {
    fail('no scenario given', 'Usage: node scripts/tv-capture/capture.mjs <scenario.json> | --all');
  }

  const results = paths.map((path) => {
    const scenario = validate(readJson(path), path);
    return capture(scenario, path);
  });

  const failed = results.filter((r) => r.status === 'error').length;
  console.log(JSON.stringify({ status: failed ? 'error' : 'success', results }, null, 2));
  process.exit(failed ? 1 : 0);
}

main();
