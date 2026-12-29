#!/usr/bin/env node
import { App } from 'aws-cdk-lib';
import { PrAutopilotStack } from '../lib/pr-autopilot-stack';

const app = new App();
new PrAutopilotStack(app, 'PrAutopilot', {
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: process.env.CDK_DEFAULT_REGION },
  model: app.node.tryGetContext('model') ?? 'us.anthropic.claude-opus-5-5',
});
