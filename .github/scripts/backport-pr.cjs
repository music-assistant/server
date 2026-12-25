// Opens the "[Backport to stable] <version>" pull request of a backport branch with
// `commit` as the first item of its list, or appends `commit` to the list of the open one.
// `title` describes the commit in that list.
async function addToBackportPullRequest({ github, context, version, branch, commit, title }) {
  const prs = await github.rest.pulls.list({
    owner: context.repo.owner,
    repo: context.repo.repo,
    state: 'open',
    head: `${context.repo.owner}:${branch}`,
    base: 'stable'
  });

  const commit_url = `https://github.com/${context.repo.owner}/${context.repo.repo}/commit/${commit}`;
  const commit_item = `- [${commit.substring(0,7)}](${commit_url}) - ${title}`;

  if (prs.data.length === 0) {
    // Create new PR with initial commit in body
    console.log('Creating new backport PR');
    await github.rest.pulls.create({
      owner: context.repo.owner,
      repo: context.repo.repo,
      title: `[Backport to stable] ${version}`,
      head: branch,
      base: 'stable',
      body: `Automated backport PR for stable release ${version} with cherry-picked commits:\n\n${commit_item}`
    });
  } else {
    // Update PR body to append new commit if not already present
    console.log('Updating existing backport PR');
    const pr = prs.data[0];
    let body = pr.body || '';

    if (!body.includes(commit.substring(0,7))) {
      // Try to find the start of the list (case-insensitive)
      const listMatch = body.match(/(cherry-picked commits:\n\n)([\s\S]*)/i);
      if (listMatch) {
        // Append to existing list
        const before = listMatch[1];
        const list = listMatch[2].trim();
        const newList = list + '\n' + commit_item;
        body = body.replace(/(cherry-picked commits:\n\n)([\s\S]*)/i, before + newList);
      } else {
        // Add new list
        body = body.trim() + `\n\nCherry-picked commits:\n\n${commit_item}`;
      }

      await github.rest.pulls.update({
        owner: context.repo.owner,
        repo: context.repo.repo,
        pull_number: pr.number,
        body
      });
    } else {
      console.log('Commit already exists in PR body, skipping update');
    }
  }
}

module.exports = { addToBackportPullRequest };
