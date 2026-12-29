import { spawnSync } from 'child_process';
import * as fs from 'fs';
import * as path from 'path';
import { CfnOutput, CustomResource, Duration, RemovalPolicy, Stack, StackProps, Tags } from 'aws-cdk-lib';
import * as agentcore from 'aws-cdk-lib/aws-bedrockagentcore';
import * as ecrAssets from 'aws-cdk-lib/aws-ecr-assets';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as logs from 'aws-cdk-lib/aws-logs';
import * as secretsmanager from 'aws-cdk-lib/aws-secretsmanager';
import * as cr from 'aws-cdk-lib/custom-resources';
import { Construct } from 'constructs';

const ROOT = path.join(__dirname, '..');
export const AGENT_NAME = 'pr-babysitter';

/** Installs the custom resource's dependencies as arm64 Lambda wheels with local pip, so synth needs no docker. */
function bundleAgentResourceLocally(outputDir: string): boolean {
  const source = path.join(ROOT, 'lambda', 'agent-resource');
  const pip = spawnSync('python3', [
    '-m', 'pip', 'install', '-q', '-r', path.join(source, 'requirements.txt'), '-t', outputDir,
    '--platform', 'manylinux2014_aarch64', '--implementation', 'cp', '--python-version', '3.12',
    '--only-binary=:all:',
  ], { stdio: 'inherit' });
  if (pip.status !== 0) {
    return false;
  }
  fs.copyFileSync(path.join(source, 'index.py'), path.join(outputDir, 'index.py'));
  return true;
}

export interface PrBabysitterStackProps extends StackProps {
  /** Bedrock inference profile ID of the agent's Claude model, such as `us.anthropic.claude-opus-5-6`. */
  readonly model: string;
}

/**
 * Claude Managed Agents on Amazon Bedrock, set up for the PR babysitter. Ports the session role, tool runner
 * role, AgentCore Runtime and caller policy from AWS's `cma-account.yaml` (with generated names and the session
 * role scoped to this one runtime), and adds the GitHub token secret, the sandbox image and the agent itself.
 */
export class PrBabysitterStack extends Stack {
  constructor(scope: Construct, id: string, props: PrBabysitterStackProps) {
    super(scope, id, props);
    const { account, region, partition } = Stack.of(this);
    const projectArn = `arn:${partition}:bedrock:${region}:${account}:project/*`;
    const sessionArns = `${projectArn}/anthropic-session/*`;

    const githubToken = new secretsmanager.Secret(this, 'GitHubToken', {
      description: 'GitHub token the PR babysitter acts as. Set it with `aws secretsmanager put-secret-value`.',
      removalPolicy: RemovalPolicy.DESTROY,
    });

    // The sandbox's role. Every command the model runs in the container can use it, so it gets only what the
    // tool runner needs plus read access to the one secret.
    const toolRunnerRole = new iam.Role(this, 'ToolRunnerRole', {
      assumedBy: new iam.ServicePrincipal('bedrock-agentcore.amazonaws.com', {
        conditions: {
          StringEquals: { 'aws:SourceAccount': account },
          ArnLike: { 'aws:SourceArn': `arn:${partition}:bedrock-agentcore:${region}:${account}:*` },
        },
      }),
    });
    toolRunnerRole.addToPrincipalPolicy(new iam.PolicyStatement({
      actions: ['logs:CreateLogGroup', 'logs:CreateLogStream', 'logs:PutLogEvents', 'logs:DescribeLogStreams'],
      resources: [`arn:${partition}:logs:${region}:${account}:log-group:/aws/bedrock-agentcore/runtimes/*`],
    }));
    toolRunnerRole.addToPrincipalPolicy(new iam.PolicyStatement({ actions: ['logs:DescribeLogGroups'], resources: ['*'] }));
    toolRunnerRole.addToPrincipalPolicy(new iam.PolicyStatement({
      actions: ['bedrock-agentcore:GetWorkloadAccessToken', 'bedrock-agentcore:GetWorkloadAccessTokenForJWT'],
      resources: [`arn:${partition}:bedrock-agentcore:${region}:${account}:workload-identity-directory/default*`],
    }));
    toolRunnerRole.addToPrincipalPolicy(new iam.PolicyStatement({
      actions: ['bedrock:CreateAnthropicSessionConnection'],
      resources: [sessionArns],
    }));
    githubToken.grantRead(toolRunnerRole);

    const image = new ecrAssets.DockerImageAsset(this, 'SandboxImage', {
      directory: path.join(ROOT, 'image'),
      platform: ecrAssets.Platform.LINUX_ARM64,
    });
    image.repository.grantPull(toolRunnerRole);

    const runtime = new agentcore.CfnRuntime(this, 'Sandbox', {
      agentRuntimeName: 'pr_babysitter_sandbox',
      description: 'PR babysitter sandbox (Claude Managed Agents tool runner)',
      agentRuntimeArtifact: { containerConfiguration: { containerUri: image.imageUri } },
      roleArn: toolRunnerRole.roleArn,
      // PUBLIC: the tool runner connects out to the service's public endpoint.
      networkConfiguration: { networkMode: 'PUBLIC' },
      protocolConfiguration: 'HTTP',
      // AgentCore stops an idle session's container after 15 minutes; the next turn starts a new one.
      lifecycleConfiguration: { idleRuntimeSessionTimeout: 900 },
      environmentVariables: {
        AWS_REGION: region,
        PR_BABYSITTER_SECRET_ID: githubToken.secretArn,
      },
    });
    runtime.platformVersion = 'V2';
    runtime.node.addDependency(toolRunnerRole);

    // The role sessions run as. The service assumes it only when it carries this tag.
    const sessionRole = new iam.Role(this, 'SessionRole', {
      maxSessionDuration: Duration.hours(1),
      assumedBy: new iam.ServicePrincipal('bedrock.amazonaws.com', {
        conditions: {
          StringEquals: { 'aws:SourceAccount': account },
          ArnLike: { 'aws:SourceArn': sessionArns },
        },
      }),
    });
    Tags.of(sessionRole).add('ManagedAgentsExecutionRole', 'enabled');
    sessionRole.addToPrincipalPolicy(new iam.PolicyStatement({
      sid: 'CallTheModel',
      actions: ['bedrock:InvokeModel', 'bedrock:InvokeModelWithResponseStream'],
      resources: [
        `arn:${partition}:bedrock:${region}:${account}:inference-profile/*.anthropic.*`,
        `arn:${partition}:bedrock:*::foundation-model/anthropic.*`,
        projectArn,
      ],
    }));
    sessionRole.addToPrincipalPolicy(new iam.PolicyStatement({
      sid: 'RunTheToolRunner',
      actions: ['bedrock-agentcore:InvokeAgentRuntime', 'bedrock-agentcore:StopRuntimeSession'],
      resources: [runtime.attrAgentRuntimeArn, `${runtime.attrAgentRuntimeArn}/runtime-endpoint/*`],
    }));

    // For the roles that start sessions (babysit.py) and for the agent custom resource below.
    const callerPolicy = new iam.ManagedPolicy(this, 'CallerPolicy', {
      description: 'Calls Claude Managed Agents for the PR babysitter and passes its session role.',
      statements: [
        new iam.PolicyStatement({ sid: 'ClaudeManagedAgents', actions: ['bedrock:*Anthropic*'], resources: [projectArn] }),
        new iam.PolicyStatement({
          sid: 'NotAToolRunner', effect: iam.Effect.DENY,
          actions: ['bedrock:CreateAnthropicSessionConnection'], resources: ['*'],
        }),
        new iam.PolicyStatement({
          sid: 'GiveAgentsModels',
          actions: ['bedrock:CreateAnthropicAgent', 'bedrock:UpdateAnthropicAgent'],
          resources: [`arn:${partition}:bedrock:${region}:${account}:inference-profile/*.anthropic.*`],
        }),
        new iam.PolicyStatement({
          sid: 'StartSessionsOnTheSandbox',
          actions: ['bedrock:CreateAnthropicSession'],
          resources: [runtime.attrAgentRuntimeArn, `${runtime.attrAgentRuntimeArn}/runtime-endpoint/*`],
        }),
        new iam.PolicyStatement({
          sid: 'PassTheSessionRole',
          actions: ['iam:PassRole'],
          resources: [sessionRole.roleArn],
          conditions: {
            StringEquals: { 'iam:PassedToService': 'bedrock.amazonaws.com' },
            ArnLike: { 'iam:AssociatedResourceArn': [`${projectArn}/anthropic-agent/*`, sessionArns] },
          },
        }),
      ],
    });

    // The agent, as a custom resource: created with the stack, a new version on each change, archived on delete.
    const agentFunction = new lambda.Function(this, 'AgentResourceFunction', {
      runtime: lambda.Runtime.PYTHON_3_12,
      architecture: lambda.Architecture.ARM_64,
      handler: 'index.handler',
      timeout: Duration.minutes(2),
      code: lambda.Code.fromAsset(path.join(ROOT, 'lambda', 'agent-resource'), {
        bundling: {
          local: { tryBundle: bundleAgentResourceLocally },
          image: lambda.Runtime.PYTHON_3_12.bundlingImage,
          platform: 'linux/arm64',
          command: ['bash', '-c', 'pip install -q -r requirements.txt -t /asset-output && cp index.py /asset-output/'],
        },
      }),
    });
    agentFunction.role!.addManagedPolicy(callerPolicy);
    const provider = new cr.Provider(this, 'AgentResourceProvider', {
      onEventHandler: agentFunction,
      logGroup: new logs.LogGroup(this, 'AgentResourceProviderLogs', {
        retention: logs.RetentionDays.ONE_MONTH,
        removalPolicy: RemovalPolicy.DESTROY,
      }),
    });
    const agent = new CustomResource(this, 'Agent', {
      serviceToken: provider.serviceToken,
      resourceType: 'Custom::ClaudeManagedAgent',
      properties: {
        Name: AGENT_NAME,
        Model: props.model,
        System: fs.readFileSync(path.join(ROOT, 'agent', 'system-prompt.md'), 'utf8'),
        SessionRoleArn: sessionRole.roleArn,
        EnvironmentArn: runtime.attrAgentRuntimeArn,
      },
    });
    agent.node.addDependency(sessionRole, callerPolicy);

    new CfnOutput(this, 'AgentId', { value: agent.getAttString('AgentId') });
    new CfnOutput(this, 'AgentVersion', { value: agent.getAttString('Version') });
    new CfnOutput(this, 'RuntimeArn', { value: runtime.attrAgentRuntimeArn });
    new CfnOutput(this, 'GitHubTokenSecretArn', { value: githubToken.secretArn });
    new CfnOutput(this, 'CallerPolicyArn', {
      value: callerPolicy.managedPolicyArn,
      description: 'Attach to the role you run babysit.py as.',
    });
  }
}
