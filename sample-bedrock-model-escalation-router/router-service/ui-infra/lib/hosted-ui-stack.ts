import * as path from "path";
import * as cdk from "aws-cdk-lib";
import { Construct } from "constructs";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as ecs from "aws-cdk-lib/aws-ecs";
import * as ecrAssets from "aws-cdk-lib/aws-ecr-assets";
import * as elbv2 from "aws-cdk-lib/aws-elasticloadbalancingv2";
import * as cognito from "aws-cdk-lib/aws-cognito";
import * as cloudfront from "aws-cdk-lib/aws-cloudfront";
import * as origins from "aws-cdk-lib/aws-cloudfront-origins";
import * as iam from "aws-cdk-lib/aws-iam";
import * as lambda from "aws-cdk-lib/aws-lambda";
import * as logs from "aws-cdk-lib/aws-logs";
import * as sam from "aws-cdk-lib/aws-sam";
import * as cr from "aws-cdk-lib/custom-resources";

export interface HostedUiStackProps extends cdk.StackProps {
  /** ARN of the AgentCore Runtime the UI calls (resolved by the deploy script). */
  runtimeArn: string;
  /** Reuse an existing Cognito user pool instead of creating one. */
  existingUserPoolId?: string;
  /** Hosted UI address from a previous deploy, put into invitation emails of a pool this stack
   *  creates. (It cannot reference the CloudFront distribution directly: the distribution depends
   *  on the pool, so that would be circular. The address is stable after the first deploy.) */
  uiUrl?: string;
  /** Existing pool's hosted-UI domain (prefix or full domain). Empty → we create one. */
  existingAuthDomain?: string;
  /** Prefix for a new Cognito domain (default: router-ui-<account>). */
  domainPrefix?: string;
  /** Only members of this Cognito group may access the UI. */
  groupName: string;
  /** Create the group (false if it already exists in a reused pool). */
  createGroup: boolean;
  /** MFA for a NEW pool: "optional" | "required" | "off". */
  mfa: string;
  /** Identity providers the app client may use, e.g. COGNITO or a federated IdP name. */
  identityProviders: string[];
  /** Optional AWS WAF web ACL (scope CLOUDFRONT, us-east-1) to attach. */
  webAclArn?: string;
  /** Version of aws-samples/cloudfront-authorization-at-edge (Serverless Application Repository). */
  authAtEdgeVersion: string;
}

const AUTH_AT_EDGE_APP =
  "arn:aws:serverlessrepo:us-east-1:520945424137:applications/cloudfront-authorization-at-edge";
const OAUTH_SCOPES = ["openid", "email", "profile"];
const UI_PORT = 8501;

/**
 * User ─HTTPS─▶ CloudFront ── Lambda@Edge (Cognito sign-in, group check) ──▶ VPC origin
 *            ─▶ internal ALB (private subnets, sticky) ─▶ ECS Fargate: Streamlit UI
 *            ─▶ AgentCore Runtime (task role: InvokeAgentRuntime on that runtime only)
 */
export class HostedUiStack extends cdk.Stack {
  constructor(scope: Construct, id: string, props: HostedUiStackProps) {
    super(scope, id, props);

    // ---------------------------------------------------------------- Cognito
    const reusePool = !!props.existingUserPoolId;
    const userPool: cognito.IUserPool = reusePool
      ? cognito.UserPool.fromUserPoolId(this, "UserPool", props.existingUserPoolId!)
      : new cognito.UserPool(this, "UserPool", {
          userPoolName: `${id}-users`,
          selfSignUpEnabled: false, // admins create users; nobody can self-register
          userInvitation: {
            emailSubject: "You're invited to the Model Escalation Router",
            emailBody:
              "Hello,<br><br>You have been invited to the Model Escalation Router" +
              (props.uiUrl ? `: <a href="${props.uiUrl}">${props.uiUrl}</a>` : ".") +
              "<br><br>Username: {username}<br>Temporary password: {####}<br><br>" +
              "You will be asked to set a new password the first time you sign in.",
          },
          signInAliases: { email: true },
          autoVerify: { email: true },
          standardAttributes: { email: { required: true, mutable: true } },
          passwordPolicy: {
            minLength: 12,
            requireLowercase: true,
            requireUppercase: true,
            requireDigits: true,
            requireSymbols: true,
            tempPasswordValidity: cdk.Duration.days(3),
          },
          mfa:
            props.mfa === "required" ? cognito.Mfa.REQUIRED : props.mfa === "off" ? cognito.Mfa.OFF : cognito.Mfa.OPTIONAL,
          mfaSecondFactor: { otp: true, sms: false },
          accountRecovery: cognito.AccountRecovery.EMAIL_ONLY,
          removalPolicy: cdk.RemovalPolicy.DESTROY,
        });

    // Hosted sign-in needs a domain on the pool. Create one unless the reused pool has one.
    let createdDomain: cognito.UserPoolDomain | undefined;
    if (!props.existingAuthDomain) {
      createdDomain = new cognito.UserPoolDomain(this, "UserPoolDomain", {
        userPool,
        cognitoDomain: { domainPrefix: props.domainPrefix || `router-ui-${this.account}` },
      });
    }

    if (props.createGroup) {
      new cognito.CfnUserPoolGroup(this, "AccessGroup", {
        userPoolId: userPool.userPoolId,
        groupName: props.groupName,
        description: "Members may sign in to the Model Escalation Router hosted UI.",
      });
    }

    const idps = props.identityProviders.length ? props.identityProviders : ["COGNITO"];
    const client = new cognito.UserPoolClient(this, "UiClient", {
      userPool,
      userPoolClientName: `${id}-ui`,
      generateSecret: true, // confidential client → Auth@Edge "static site" mode, HttpOnly cookies
      preventUserExistenceErrors: true,
      authFlows: {},
      oAuth: {
        flows: { authorizationCodeGrant: true },
        scopes: [cognito.OAuthScope.OPENID, cognito.OAuthScope.EMAIL, cognito.OAuthScope.PROFILE],
        // Placeholders: replaced below with the CloudFront URL once the distribution exists.
        callbackUrls: ["https://example.com/will-be-replaced"],
        logoutUrls: ["https://example.com/will-be-replaced"],
      },
      supportedIdentityProviders: idps.map((p) =>
        p.toUpperCase() === "COGNITO"
          ? cognito.UserPoolClientIdentityProvider.COGNITO
          : cognito.UserPoolClientIdentityProvider.custom(p),
      ),
      idTokenValidity: cdk.Duration.hours(1),
      accessTokenValidity: cdk.Duration.hours(1),
      refreshTokenValidity: cdk.Duration.hours(12),
    });

    // -------------------------------------------- Auth@Edge (AWS-maintained sample)
    // aws-samples/cloudfront-authorization-at-edge in "auth-only" reuse mode: it deploys the
    // Lambda@Edge handlers (into us-east-1 automatically) and we attach them to our own
    // distribution. EnableSPAMode=false → HttpOnly cookies + client secret.
    // The Auth@Edge template has always-created resources that reference its own optional
    // UserPool via Fn::If. If UserPoolArn is resolvable while CloudFormation builds the nested
    // change set (an existing pool's ARN is), the condition is evaluated early, UserPool is
    // pruned, and the change set fails with "Unresolved resource dependencies [UserPool]".
    // A new pool's ARN is only known at deploy time, which avoids that. For an existing pool we
    // get the same behavior by reading its ARN at deploy time (read-only DescribeUserPool,
    // which also verifies the pool exists). Nothing on the existing pool is modified.
    let edgeUserPoolArn = userPool.userPoolArn;
    if (reusePool) {
      const poolLookup = new cr.AwsCustomResource(this, "ExistingUserPoolLookup", {
        onUpdate: {
          service: "CognitoIdentityServiceProvider",
          action: "describeUserPool",
          parameters: { UserPoolId: props.existingUserPoolId },
          physicalResourceId: cr.PhysicalResourceId.of(`${props.existingUserPoolId}-lookup`),
          outputPaths: ["UserPool.Arn"],
        },
        policy: cr.AwsCustomResourcePolicy.fromStatements([
          new iam.PolicyStatement({ actions: ["cognito-idp:DescribeUserPool"], resources: [userPool.userPoolArn] }),
        ]),
        installLatestAwsSdk: false,
      });
      edgeUserPoolArn = poolLookup.getResponseField("UserPool.Arn");
    }

    const authAtEdge = new sam.CfnApplication(this, "AuthAtEdge", {
      location: { applicationId: AUTH_AT_EDGE_APP, semanticVersion: props.authAtEdgeVersion },
      parameters: {
        CreateCloudFrontDistribution: "false",
        EnableSPAMode: "false",
        UserPoolArn: edgeUserPoolArn,
        UserPoolClientId: client.userPoolClientId,
        UserPoolGroupName: props.groupName,
        OAuthScopes: OAUTH_SCOPES.join(","),
      },
    });
    if (createdDomain) authAtEdge.node.addDependency(createdDomain);
    const edgeFn = (name: string, output: string) =>
      lambda.Version.fromVersionArn(this, name, authAtEdge.getAtt(`Outputs.${output}`).toString());
    const checkAuth = edgeFn("CheckAuthFn", "CheckAuthHandler");
    const parseAuth = edgeFn("ParseAuthFn", "ParseAuthHandler");
    const refreshAuth = edgeFn("RefreshAuthFn", "RefreshAuthHandler");
    const signOut = edgeFn("SignOutFn", "SignOutHandler");

    // ------------------------------------------------------------- Network
    // Private subnets for the ALB and tasks; one NAT gateway for task egress (ECR, Logs,
    // AgentCore, Cognito JWKS). Nothing in this VPC is internet-facing.
    const vpc = new ec2.Vpc(this, "Vpc", {
      maxAzs: 2,
      natGateways: 1,
      subnetConfiguration: [
        { name: "public", subnetType: ec2.SubnetType.PUBLIC, cidrMask: 24 },
        { name: "private", subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS, cidrMask: 22 },
      ],
    });

    // ------------------------------------------------------- ECS / Fargate
    const cluster = new ecs.Cluster(this, "Cluster", { vpc, containerInsightsV2: ecs.ContainerInsights.ENABLED });

    const taskDef = new ecs.FargateTaskDefinition(this, "TaskDef", {
      cpu: 512,
      memoryLimitMiB: 1024,
      runtimePlatform: {
        cpuArchitecture: ecs.CpuArchitecture.ARM64,
        operatingSystemFamily: ecs.OperatingSystemFamily.LINUX,
      },
    });
    // Least privilege: the UI may only invoke this one AgentCore Runtime.
    taskDef.taskRole.addToPrincipalPolicy(
      new iam.PolicyStatement({
        actions: ["bedrock-agentcore:InvokeAgentRuntime"],
        resources: [props.runtimeArn, `${props.runtimeArn}/*`],
      }),
    );

    taskDef.addContainer("ui", {
      image: ecs.ContainerImage.fromAsset(path.join(__dirname, "..", "..", "ui"), {
        platform: ecrAssets.Platform.LINUX_ARM64,
      }),
      portMappings: [{ containerPort: UI_PORT }],
      environment: {
        AGENT_RUNTIME_ARN: props.runtimeArn,
        AWS_REGION: this.region,
        COGNITO_REGION: this.region,
        COGNITO_USER_POOL_ID: userPool.userPoolId,
        COGNITO_CLIENT_ID: client.userPoolClientId,
        COGNITO_REQUIRED_GROUP: props.groupName,
      },
      logging: ecs.LogDrivers.awsLogs({
        streamPrefix: "ui",
        logGroup: new logs.LogGroup(this, "UiLogs", {
          retention: logs.RetentionDays.ONE_MONTH,
          removalPolicy: cdk.RemovalPolicy.DESTROY,
        }),
      }),
    });

    const albSg = new ec2.SecurityGroup(this, "AlbSg", {
      vpc,
      description: "Internal ALB: HTTP from CloudFront (VPC origin) only",
      allowAllOutbound: false,
    });
    albSg.addIngressRule(
      ec2.Peer.prefixList(
        ec2.PrefixList.fromLookup(this, "CloudFrontOriginFacing", {
          prefixListName: "com.amazonaws.global.cloudfront.origin-facing",
        }).prefixListId,
      ),
      ec2.Port.tcp(80),
      "CloudFront origin-facing",
    );

    const svcSg = new ec2.SecurityGroup(this, "ServiceSg", {
      vpc,
      description: "UI tasks: traffic from the internal ALB only",
      allowAllOutbound: true,
    });
    svcSg.addIngressRule(albSg, ec2.Port.tcp(UI_PORT), "From internal ALB");
    albSg.addEgressRule(svcSg, ec2.Port.tcp(UI_PORT), "To UI tasks");

    const service = new ecs.FargateService(this, "Service", {
      cluster,
      taskDefinition: taskDef,
      desiredCount: 1,
      securityGroups: [svcSg],
      vpcSubnets: { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
      assignPublicIp: false,
      circuitBreaker: { rollback: true },
      minHealthyPercent: 100,
    });
    const scaling = service.autoScaleTaskCount({ minCapacity: 1, maxCapacity: 4 });
    scaling.scaleOnCpuUtilization("Cpu", { targetUtilizationPercent: 60 });

    const alb = new elbv2.ApplicationLoadBalancer(this, "Alb", {
      vpc,
      internetFacing: false, // reachable only through the CloudFront VPC origin
      securityGroup: albSg,
      vpcSubnets: { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
      idleTimeout: cdk.Duration.hours(1), // long-lived Streamlit websockets
      dropInvalidHeaderFields: true,
    });
    const listener = alb.addListener("Http", { port: 80, open: false });
    listener.addTargets("Ui", {
      port: UI_PORT,
      protocol: elbv2.ApplicationProtocol.HTTP,
      targets: [service],
      healthCheck: { path: "/_stcore/health", healthyHttpCodes: "200" },
      // Streamlit keeps per-session state in the task: pin each browser to one task.
      stickinessCookieDuration: cdk.Duration.days(1),
      deregistrationDelay: cdk.Duration.seconds(30),
    });

    // ----------------------------------------------------------- CloudFront
    const appOrigin = origins.VpcOrigin.withApplicationLoadBalancer(alb, {
      protocolPolicy: cloudfront.OriginProtocolPolicy.HTTP_ONLY,
      readTimeout: cdk.Duration.seconds(60),
    });
    // Auth@Edge handlers generate the response themselves; this origin is never contacted.
    const dummyOrigin = new origins.HttpOrigin("example.org");

    const authBehavior = (fn: lambda.IVersion): cloudfront.BehaviorOptions => ({
      origin: dummyOrigin,
      viewerProtocolPolicy: cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
      cachePolicy: cloudfront.CachePolicy.CACHING_DISABLED,
      edgeLambdas: [{ functionVersion: fn, eventType: cloudfront.LambdaEdgeEventType.VIEWER_REQUEST }],
    });

    // Security headers via CloudFront's native response headers policy (no Lambda needed).
    const securityHeaders = new cloudfront.ResponseHeadersPolicy(this, "SecurityHeaders", {
      comment: `${id} security headers`,
      securityHeadersBehavior: {
        strictTransportSecurity: {
          accessControlMaxAge: cdk.Duration.days(365),
          includeSubdomains: true,
          preload: true,
          override: true,
        },
        contentTypeOptions: { override: true },
        frameOptions: { frameOption: cloudfront.HeadersFrameOption.DENY, override: true },
        referrerPolicy: { referrerPolicy: cloudfront.HeadersReferrerPolicy.SAME_ORIGIN, override: true },
        contentSecurityPolicy: { contentSecurityPolicy: "frame-ancestors 'none'", override: true },
      },
    });

    const distribution = new cloudfront.Distribution(this, "Distribution", {
      comment: `${id} — Model Escalation Router UI`,
      priceClass: cloudfront.PriceClass.PRICE_CLASS_100,
      httpVersion: cloudfront.HttpVersion.HTTP2_AND_3,
      webAclId: props.webAclArn || undefined,
      defaultBehavior: {
        origin: appOrigin,
        viewerProtocolPolicy: cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
        allowedMethods: cloudfront.AllowedMethods.ALLOW_ALL,
        cachePolicy: cloudfront.CachePolicy.CACHING_DISABLED,
        originRequestPolicy: cloudfront.OriginRequestPolicy.ALL_VIEWER, // cookies + websocket headers
        // Viewer-request only: CloudFront does not allow origin-request/response Lambda@Edge
        // associations on a VPC origin. Security headers come from responseHeadersPolicy.
        edgeLambdas: [{ functionVersion: checkAuth, eventType: cloudfront.LambdaEdgeEventType.VIEWER_REQUEST }],
        responseHeadersPolicy: securityHeaders,
      },
      additionalBehaviors: {
        "/parseauth": authBehavior(parseAuth),
        "/refreshauth": authBehavior(refreshAuth),
        "/signout": authBehavior(signOut),
      },
    });

    // Point the app client at the CloudFront URL. Runs on every deploy so a client update
    // can never leave the placeholder callback URLs in place.
    const uiUrl = `https://${distribution.distributionDomainName}`;
    const clientConfig = {
      UserPoolId: userPool.userPoolId,
      ClientId: client.userPoolClientId,
      ClientName: `${id}-ui`,
      AllowedOAuthFlowsUserPoolClient: true,
      AllowedOAuthFlows: ["code"],
      AllowedOAuthScopes: OAUTH_SCOPES,
      SupportedIdentityProviders: idps,
      CallbackURLs: [`${uiUrl}/parseauth`],
      LogoutURLs: [`${uiUrl}/`],
      PreventUserExistenceErrors: "ENABLED",
      ExplicitAuthFlows: ["ALLOW_REFRESH_TOKEN_AUTH"],
      IdTokenValidity: 60,
      AccessTokenValidity: 60,
      RefreshTokenValidity: 720,
      TokenValidityUnits: { IdToken: "minutes", AccessToken: "minutes", RefreshToken: "minutes" },
    };
    const setCallbacks = new cr.AwsCustomResource(this, "SetClientCallbackUrls", {
      onUpdate: {
        service: "CognitoIdentityServiceProvider",
        action: "updateUserPoolClient",
        parameters: clientConfig,
        physicalResourceId: cr.PhysicalResourceId.of(`${id}-client-callbacks-${Date.now()}`),
      },
      policy: cr.AwsCustomResourcePolicy.fromStatements([
        new iam.PolicyStatement({ actions: ["cognito-idp:UpdateUserPoolClient"], resources: [userPool.userPoolArn] }),
      ]),
      installLatestAwsSdk: false,
    });
    setCallbacks.node.addDependency(distribution);
    setCallbacks.node.addDependency(client);

    // -------------------------------------------------------------- Outputs
    new cdk.CfnOutput(this, "UiUrl", { value: uiUrl, description: "Hosted UI (sign-in required)" });
    new cdk.CfnOutput(this, "UserPoolId", { value: userPool.userPoolId });
    new cdk.CfnOutput(this, "UserPoolClientId", { value: client.userPoolClientId });
    new cdk.CfnOutput(this, "AccessGroupName", { value: props.groupName });
    new cdk.CfnOutput(this, "ReusedUserPool", { value: reusePool ? "true" : "false" });
  }
}
