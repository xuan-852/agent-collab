const os = require('os');
const path = require('path');

const configDir = path.join(os.homedir(), '.config', 'agent-mail');

module.exports = {
  apps: [
    {
      name: 'agent-mail-wake',
      script: path.join(__dirname, 'mail-wake.cjs'),
      autorestart: true,
      windowsHide: true,
      env: {
        AGENT_MAIL_ROUTES: path.join(configDir, 'routes.json'),
        AGENT_MAIL_HOST: '127.0.0.1',
        AGENT_MAIL_PORT: '8765',
        AGENT_MAIL_WAKE_POLL_MS: '5000'
      }
    }
  ]
};
