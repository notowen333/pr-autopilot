import { App } from 'aws-cdk-lib';
import { Match, Template } from 'aws-cdk-lib/assertions';
import { PrBabysitterStack } from '../lib/pr-babysitter-stack';

// Skip asset bundling (it needs docker); the template is what these tests check.
const app = new App({ context: { 'aws:cdk:bundling-stacks': [] } });
const stack = new PrBabysitterStack(app, 'Test', {
  env: { account: '111122223333', region: 'us-west-2' },
  model: 'us.anthropic.claude-opus-5-6',
});
const template = Template.fromStack(stack);

test('the session role carries the tag the service requires', () => {
  template.hasResourceProperties('AWS::IAM::Role', {
    AssumeRolePolicyDocument: Match.objectLike({
      Statement: [Match.objectLike({ Principal: { Service: 'bedrock.amazonaws.com' } })],
    }),
    Tags: Match.arrayWith([{ Key: 'ManagedAgentsExecutionRole', Value: 'enabled' }]),
  });
});

test('the sandbox is a V2 AgentCore runtime that knows the secret', () => {
  template.hasResourceProperties('AWS::BedrockAgentCore::Runtime', {
    NetworkConfiguration: { NetworkMode: 'PUBLIC' },
    PlatformVersion: 'V2',
    EnvironmentVariables: Match.objectLike({ PR_BABYSITTER_SECRET_ID: Match.anyValue() }),
  });
});

test('only the tool runner role can read the token', () => {
  const readers = Object.values(template.findResources('AWS::IAM::Policy')).filter((policy) =>
    JSON.stringify(policy).includes('secretsmanager:GetSecretValue'));
  expect(readers).toHaveLength(1);
  expect(JSON.stringify(readers[0])).toContain('ToolRunnerRole');
});

test('the agent is a custom resource with the system prompt and model', () => {
  template.hasResourceProperties('Custom::ClaudeManagedAgent', {
    Name: 'pr-babysitter',
    Model: 'us.anthropic.claude-opus-5-6',
    System: Match.stringLikeRegexp('@strandly-the-agent'),
  });
});
