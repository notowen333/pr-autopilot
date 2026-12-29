#!/usr/bin/env node
import { App } from 'aws-cdk-lib';
import { PrBabysitterStack } from '../lib/pr-babysitter-stack';

const app = new App();
new PrBabysitterStack(app, 'PrBabysitter', {
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: process.env.CDK_DEFAULT_REGION },
  model: app.node.tryGetContext('model') ?? 'us.anthropic.claude-opus-5-6',
});
