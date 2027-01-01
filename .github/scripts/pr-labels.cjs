// The release-notes labels a pull request can carry. The pull request
// template puts each one in backticks at the end of a "Types of changes"
// checkbox bullet, e.g.  - [x] CI / workflow change — `ci`
const KNOWN = [
  'breaking-change', 'bugfix', 'refactor',
  'new-feature', 'enhancement', 'new-provider',
  'maintenance', 'ci', 'dependencies', 'documentation',
];

// Optional label nominating a PR for the release blog post, on top of the type label.
const NOTEWORTHY = 'noteworthy-change';

// Label changes by this account are the Apply job's own, every other one counts as set by hand.
const APPLY_BOT = 'github-actions[bot]';

// Returns { label } for a ticked box, { existing } for a known label already on the PR, else { error }.
function chooseLabel(pr) {
  const ticked = [];
  for (const name of tickedNames(pr)) {
    if (KNOWN.includes(name) && !ticked.includes(name)) {
      ticked.push(name);
    }
  }
  if (ticked.length > 1) {
    return {
      error: `Multiple "Types of changes" checkboxes are ticked ` +
        `(${ticked.join(', ')}). Tick exactly one.`,
    };
  }
  // A ticked box wins over a label already on the pull request, unless a
  // person set that label by hand (see handSetLabels). That keeps the
  // label in step when someone reconsiders the type after opening. Only
  // with nothing ticked does a label already on the pull request count,
  // covering pull requests opened without the template.
  // Two or more known labels are ambiguous, so those fail rather than guess.
  if (ticked.length === 1) {
    return { label: ticked[0] };
  }
  const existing = (pr.labels || [])
    .map(l => l.name)
    .filter(n => KNOWN.includes(n));
  if (existing.length === 1) {
    return { existing: existing[0] };
  }
  return {
    error: 'No "Types of changes" checkbox is ticked in the PR ' +
      'description. Edit the description and tick exactly ' +
      'one box so this PR can be release-noted.',
  };
}

function isNoteworthy(pr) {
  return tickedNames(pr).includes(NOTEWORTHY);
}

// Returns { type, noteworthy } from a pull request's issue events in order: the known label a person
// added last and no person removed, and true or false once a person added or removed NOTEWORTHY.
function handSetLabels(events) {
  const types = [];
  let noteworthy;
  for (const e of events) {
    if (!['labeled', 'unlabeled'].includes(e.event) || e.actor?.login === APPLY_BOT) {
      continue;
    }
    const added = e.event === 'labeled';
    const name = e.label.name;
    if (name === NOTEWORTHY) {
      noteworthy = added;
    } else if (KNOWN.includes(name)) {
      if (types.includes(name)) {
        types.splice(types.indexOf(name), 1);
      }
      if (added) {
        types.push(name);
      }
    }
  }
  return { type: types.at(-1), noteworthy };
}

// The backticked name of each ticked checkbox bullet in the PR description.
function tickedNames(pr) {
  const re = /^\s*-\s*\[x\][^`\n]*`([^`]+)`/gim;
  return [...(pr.body || '').matchAll(re)].map(m => m[1].trim());
}

module.exports = { KNOWN, NOTEWORTHY, chooseLabel, handSetLabels, isNoteworthy };
