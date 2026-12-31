# Security

## Reporting a problem

Please do not open a public issue for a security problem. Use **Report a vulnerability** on the repository's Security page. If that is not available, open a [bug report](https://github.com/BillyMRX1/atlas/issues/new?template=1-bug.yml) that only asks for a private contact and gives no details.

Say what an attacker could do, how to reproduce it with made-up data, and the output of `atlas version`. Do not include real keys, logs or files from your Atlas home.

## Supported versions

Atlas is a preview. Only the newest version gets fixes. There is no promised time for an answer.

## What counts

For example: a worker that reads or writes outside its project, an approval that something other than the owner can give, a sandbox that is skipped instead of refused, a secret in stored output, or a provider used without authorization.

Known limits, such as what cloud workers can read, are listed in [docs/security-model.md](docs/security-model.md).
