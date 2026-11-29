module.exports = {
  apps: [{
    name: "capbot",
    script: "capbot.py",
    interpreter: "python3",
    args: "--loop 120",
    cwd: __dirname,
    autorestart: true,
    restart_delay: 10000,
    env: {
      PYTHONUNBUFFERED: "1",           // so logs show up in `pm2 logs` immediately
      DISCORD_WEBHOOK_URL: "https://discord.com/api/webhooks/REPLACE_ME",
      // CAP_LOCATIONS: "-36.88,174.75", // your house; default covers Auckland broadly
      // CAP_BUFFER_KM: "10",
      // CAP_MIN_QUAKE_MAG: "3.5",         // quakes near your locations
      // CAP_NATIONWIDE_QUAKE_MAG: "6.5",  // quakes anywhere in NZ; "0" = off
      // CAP_PING: "here",               // or a role ID; pings on Severe/Extreme only
    },
  }],
};
