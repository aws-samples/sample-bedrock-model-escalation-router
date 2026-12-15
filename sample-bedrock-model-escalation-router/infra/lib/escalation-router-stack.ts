import * as cdk from "aws-cdk-lib";
import * as lambda from "aws-cdk-lib/aws-lambda";
import * as dynamodb from "aws-cdk-lib/aws-dynamodb";
import * as iam from "aws-cdk-lib/aws-iam";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as ecs from "aws-cdk-lib/aws-ecs";
import * as ecsPatterns from "aws-cdk-lib/aws-ecs-patterns";
import * as ecrAssets from "aws-cdk-lib/aws-ecr-assets";
import * as cloudfront from "aws-cdk-lib/aws-cloudfront";
import * as origins from "aws-cdk-lib/aws-cloudfront-origins";
import * as cr from "aws-cdk-lib/custom-resources";
import * as cognito from "aws-cdk-lib/aws-cognito";
import { Construct } from "constructs";
import * as path from "path";

export class EscalationRouterStack extends cdk.Stack {
  constructor(scope: Construct, id: string, props?: cdk.StackProps) {
    super(scope, id, props);

    // --- Router (P0) ---

    const requestsTable = new dynamodb.Table(this, "RequestsTable", {
      tableName: "EscalationRouterRequests",
      partitionKey: { name: "request_id", type: dynamodb.AttributeType.STRING },
      sortKey: { name: "timestamp", type: dynamodb.AttributeType.NUMBER },
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    });

    // Central governance policy — the ACTIVE config (models per tier, threshold,
    // budget) that admins set and the router enforces. One item, id="active".
    const policyTable = new dynamodb.Table(this, "PolicyTable", {
      tableName: "EscalationRouterPolicy",
      partitionKey: { name: "policy_id", type: dynamodb.AttributeType.STRING },
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    });

    const bedrockPolicy = new iam.PolicyStatement({
      actions: ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream", "bedrock:Converse", "bedrock:ConverseStream"],
      resources: [
        "arn:aws:bedrock:*::foundation-model/*",
        "arn:aws:bedrock:*:*:inference-profile/*",
      ],
    });

    const routerFunction = new lambda.Function(this, "RouterFunction", {
      functionName: "EscalationRouter",
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: "app.handler",
      code: lambda.Code.fromAsset(
        path.join(__dirname, "../../lambda/router"),
        {
          bundling: {
            image: lambda.Runtime.PYTHON_3_12.bundlingImage,
            command: [
              "bash",
              "-c",
              "pip install --platform manylinux2014_x86_64 --target /asset-output --implementation cp --python-version 3.12 --only-binary=:all: --upgrade -r requirements.txt && cp -au . /asset-output",
            ],
          },
        }
      ),
      timeout: cdk.Duration.seconds(120),
      memorySize: 512,
      environment: {
        REQUESTS_TABLE: requestsTable.tableName,
        POLICY_TABLE: policyTable.tableName,
        CONFIDENCE_THRESHOLD: "0.7",
        MAX_ESCALATION_TIER: "3",
        PER_REQUEST_BUDGET_CAP: "1.00",
        HELPER_MODEL_ID: process.env.HELPER_MODEL_ID ?? "us.amazon.nova-micro-v1:0",
      },
    });

    requestsTable.grantWriteData(routerFunction);
    policyTable.grantReadData(routerFunction);
    routerFunction.addToRolePolicy(bedrockPolicy);

    const routerUrl = routerFunction.addFunctionUrl({
      authType: lambda.FunctionUrlAuthType.AWS_IAM,
      cors: {
        allowedOrigins: ["*"],
        allowedMethods: [lambda.HttpMethod.POST],
        allowedHeaders: ["Content-Type"],
      },
    });

    // --- Workflow (P1) ---

    const workflowsTable = new dynamodb.Table(this, "WorkflowsTable", {
      tableName: "EscalationRouterWorkflows",
      partitionKey: { name: "workflow_id", type: dynamodb.AttributeType.STRING },
      sortKey: { name: "timestamp", type: dynamodb.AttributeType.NUMBER },
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    });

    const workflowFunction = new lambda.Function(this, "WorkflowFunction", {
      functionName: "EscalationRouterWorkflow",
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: "app.handler",
      code: lambda.Code.fromAsset(
        path.join(__dirname, "../../lambda/workflow"),
        {
          bundling: {
            image: lambda.Runtime.PYTHON_3_12.bundlingImage,
            command: [
              "bash",
              "-c",
              "pip install --platform manylinux2014_x86_64 --target /asset-output --implementation cp --python-version 3.12 --only-binary=:all: --upgrade -r requirements.txt && cp -au . /asset-output",
            ],
          },
        }
      ),
      timeout: cdk.Duration.seconds(300),
      memorySize: 1024,
      environment: {
        WORKFLOWS_TABLE: workflowsTable.tableName,
        CONFIDENCE_THRESHOLD: "0.7",
      },
    });

    workflowsTable.grantWriteData(workflowFunction);
    workflowFunction.addToRolePolicy(bedrockPolicy);

    const workflowUrl = workflowFunction.addFunctionUrl({
      authType: lambda.FunctionUrlAuthType.AWS_IAM,
      cors: {
        allowedOrigins: ["*"],
        allowedMethods: [lambda.HttpMethod.POST],
        allowedHeaders: ["Content-Type"],
      },
    });

    // --- Dashboard (ECS Fargate + ALB) ---
    // Fargate behind an Application Load Balancer, which fully supports the
    // persistent WebSocket connection Streamlit needs (App Runner does not).

    // Task role: what the running container's code uses at runtime.
    // Needs to invoke both Lambda Function URLs (SigV4) and read DynamoDB for the metrics tab.
    const dashboardTaskRole = new iam.Role(this, "DashboardTaskRole", {
      assumedBy: new iam.ServicePrincipal("ecs-tasks.amazonaws.com"),
    });

    routerFunction.grantInvokeUrl(dashboardTaskRole);
    workflowFunction.grantInvokeUrl(dashboardTaskRole);
    requestsTable.grantReadData(dashboardTaskRole);
    workflowsTable.grantReadData(dashboardTaskRole);
    // Admins set the governance policy from the dashboard → needs read+write here.
    policyTable.grantReadWriteData(dashboardTaskRole);

    // --- Cognito auth for the dashboard ---
    // Users log in with a username/password. Group membership (admins/viewers)
    // controls what the dashboard exposes.
    const userPool = new cognito.UserPool(this, "DashboardUserPool", {
      userPoolName: "ai-governance-dashboard-users",
      selfSignUpEnabled: false, // admins create users; no open sign-up
      signInAliases: { username: true, email: true },
      passwordPolicy: {
        minLength: 8,
        requireLowercase: true,
        requireUppercase: true,
        requireDigits: true,
        requireSymbols: false,
      },
      accountRecovery: cognito.AccountRecovery.EMAIL_ONLY,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    });

    // App client using direct username/password auth (USER_PASSWORD_AUTH),
    // so the dashboard can authenticate via boto3 without a redirect flow.
    const userPoolClient = new cognito.UserPoolClient(this, "DashboardUserPoolClient", {
      userPool,
      authFlows: { userPassword: true },
      generateSecret: false, // public client (no secret) — required for the boto3 flow
    });

    // Role groups — a user's group determines admin vs viewer capabilities.
    new cognito.CfnUserPoolGroup(this, "AdminsGroup", {
      userPoolId: userPool.userPoolId,
      groupName: "admins",
      description: "Full access: routing config, model selection, budgets, metrics",
    });
    new cognito.CfnUserPoolGroup(this, "ViewersGroup", {
      userPoolId: userPool.userPoolId,
      groupName: "viewers",
      description: "Read-only access: comparison and metrics",
    });

    // The dashboard task authenticates users against Cognito.
    dashboardTaskRole.addToPolicy(
      new iam.PolicyStatement({
        actions: ["cognito-idp:InitiateAuth", "cognito-idp:GetUser", "cognito-idp:AdminListGroupsForUser"],
        resources: [userPool.userPoolArn],
      })
    );

    // Build the Streamlit image from the dashboard/ Dockerfile, push to ECR automatically.
    const dashboardImage = new ecrAssets.DockerImageAsset(this, "DashboardImage", {
      directory: path.join(__dirname, "../../dashboard"),
      platform: ecrAssets.Platform.LINUX_AMD64,
    });

    const vpc = new ec2.Vpc(this, "DashboardVpc", {
      maxAzs: 2,
      natGateways: 1,
    });

    const cluster = new ecs.Cluster(this, "DashboardCluster", { vpc });

    const dashboardService = new ecsPatterns.ApplicationLoadBalancedFargateService(
      this,
      "DashboardService",
      {
        cluster,
        cpu: 512,
        memoryLimitMiB: 1024,
        desiredCount: 1,
        publicLoadBalancer: true,
        taskImageOptions: {
          image: ecs.ContainerImage.fromDockerImageAsset(dashboardImage),
          containerPort: 8080,
          taskRole: dashboardTaskRole,
          environment: {
            AWS_REGION: this.region,
            ROUTER_FUNCTION_URL: routerUrl.url,
            WORKFLOW_FUNCTION_URL: workflowUrl.url,
            REQUESTS_TABLE: requestsTable.tableName,
            WORKFLOWS_TABLE: workflowsTable.tableName,
            POLICY_TABLE: policyTable.tableName,
            COGNITO_USER_POOL_ID: userPool.userPoolId,
            COGNITO_CLIENT_ID: userPoolClient.userPoolClientId,
          },
        },
      }
    );

    // Streamlit's health endpoint (ALB target group health check).
    dashboardService.targetGroup.configureHealthCheck({
      path: "/_stcore/health",
      healthyHttpCodes: "200",
    });

    // WebSocket connections are long-lived; give the ALB a generous idle timeout.
    dashboardService.loadBalancer.setAttribute("idle_timeout.timeout_seconds", "3600");

    // Lock the ALB security group to CloudFront's origin-facing managed prefix list.
    // The ALB is internet-facing but only accepts traffic from CloudFront edge IPs,
    // so it won't be flagged as world-open by internal security scanners.
    const cfPrefixList = new cr.AwsCustomResource(this, "CloudFrontPrefixList", {
      onUpdate: {
        service: "EC2",
        action: "describeManagedPrefixLists",
        parameters: {
          Filters: [{ Name: "prefix-list-name", Values: ["com.amazonaws.global.cloudfront.origin-facing"] }],
        },
        physicalResourceId: cr.PhysicalResourceId.of("CloudFrontPrefixList"),
      },
      policy: cr.AwsCustomResourcePolicy.fromSdkCalls({
        resources: cr.AwsCustomResourcePolicy.ANY_RESOURCE,
      }),
    });
    const cfPrefixListId = cfPrefixList.getResponseField("PrefixLists.0.PrefixListId");

    // Remove the default open ingress the ALB pattern creates, replace with CloudFront-only.
    const albSg = dashboardService.loadBalancer.connections.securityGroups[0];
    const cfnSg = albSg.node.defaultChild as ec2.CfnSecurityGroup;
    cfnSg.addPropertyOverride("SecurityGroupIngress", [
      {
        SourcePrefixListId: cfPrefixListId,
        IpProtocol: "tcp",
        FromPort: 80,
        ToPort: 80,
        Description: "CloudFront origin-facing only",
      },
    ]);

    // CloudFront in front of the ALB — provides HTTPS via the default *.cloudfront.net
    // certificate (no ACM cert to manage) and fully supports WebSockets for Streamlit.
    const distribution = new cloudfront.Distribution(this, "DashboardCdn", {
      defaultBehavior: {
        origin: new origins.LoadBalancerV2Origin(dashboardService.loadBalancer, {
          protocolPolicy: cloudfront.OriginProtocolPolicy.HTTP_ONLY,
        }),
        viewerProtocolPolicy: cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
        allowedMethods: cloudfront.AllowedMethods.ALLOW_ALL,
        cachePolicy: cloudfront.CachePolicy.CACHING_DISABLED,
        originRequestPolicy: cloudfront.OriginRequestPolicy.ALL_VIEWER,
      },
      comment: "AI Governance Dashboard",
    });

    // --- Outputs ---

    new cdk.CfnOutput(this, "CognitoUserPoolId", {
      value: userPool.userPoolId,
      description: "Create dashboard users here (Cognito console → this pool → Users)",
    });

    new cdk.CfnOutput(this, "CognitoClientId", {
      value: userPoolClient.userPoolClientId,
      description: "Cognito app client ID used by the dashboard login",
    });

    new cdk.CfnOutput(this, "DashboardUrl", {
      value: `https://${distribution.distributionDomainName}`,
      description: "Streamlit dashboard (CloudFront → ALB → Fargate)",
    });

    new cdk.CfnOutput(this, "RouterFunctionUrl", {
      value: routerUrl.url,
      description: "Model Escalation Router API endpoint",
    });

    new cdk.CfnOutput(this, "WorkflowFunctionUrl", {
      value: workflowUrl.url,
      description: "Agentic Workflow API endpoint",
    });

    new cdk.CfnOutput(this, "RequestsTableName", {
      value: requestsTable.tableName,
    });

    new cdk.CfnOutput(this, "WorkflowsTableName", {
      value: workflowsTable.tableName,
    });
  }
}
