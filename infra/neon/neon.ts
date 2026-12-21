import { defineConfig } from "@neon/config/v1";

export default defineConfig({
  functions: {
    usagepurge: {
      name: "Proxy usage retention",
      source: "./src/index.ts",
      env: {
        USAGE_RETENTION_DATABASE_URL: {
          value: process.env.USAGE_RETENTION_DATABASE_URL,
          required: false,
          onUndefined: "skip",
        },
      },
    },
  },
  triggers: {
    usagepurge: {
      type: "schedule",
      function: "usagepurge",
      cron: "0 * * * *",
    },
  },
});
