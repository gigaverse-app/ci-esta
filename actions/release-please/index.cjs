// Installs the locked dependencies beside the action, then runs it. Lifecycle scripts never run,
// and npm never sees the release token.
const { spawnSync } = require('node:child_process');

const { INPUT_TOKEN: _token, ...env } = process.env;
const npm = spawnSync('npm', ['ci', '--ignore-scripts', '--no-audit', '--no-fund', '--loglevel=error'], {
  cwd: __dirname, env, stdio: 'inherit', shell: process.platform === 'win32',
});
if (npm.error?.code === 'ENOENT') {
  console.log('::error::release-please needs npm on this runner. Add actions/setup-node before this action.');
  process.exitCode = 1;
} else if (npm.status !== 0) {
  console.log('::error::Could not install the locked release-please dependencies.');
  process.exitCode = 1;
} else {
  require('./run.cjs').main();
}
