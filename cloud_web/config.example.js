window.KIOSK_CONFIG = {
  // Copy this file to `cloud_web/config.js` (gitignored) if you want pre-filled EMQX WSS defaults.
  // Otherwise, configure credentials directly inside the web portal's Settings modal.
  host: "",          // e.g. "xxxxx.ala.us-east-1.emqxsl.com"
  port: 8084,        // EMQX Cloud Serverless WSS port
  path: "/mqtt",     // WebSocket path
  username: "",      // EMQX client username
  password: "",      // EMQX client password
  kioskId: "kiosk-01"
};
