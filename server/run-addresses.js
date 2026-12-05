import { spawnSync } from 'node:child_process';

const run = spawnSync('.addresses/bin/python', ['server/addresses.py'], { stdio: 'inherit' });
if (run.error) console.error(run.error.message);
process.exitCode = run.status ?? 1;
