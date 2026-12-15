#!/usr/bin/env node
import * as cdk from "aws-cdk-lib";
import { HostedUiStack } from "../lib/hosted-ui-stack";

// All values come from the deploy script (-c key=value) / the caller's AWS environment.
// Nothing here is account- or resource-specific.
const app = new cdk.App();
const ctx = (k: string, d = "") => (app.node.tryGetContext(k) ?? d).toString().trim();

const runtimeArn = ctx("runtimeArn");
if (!runtimeArn) {
  throw new Error("Missing context 'runtimeArn' — run scripts/deploy_ui.sh (it resolves this for you).");
}

new HostedUiStack(app, ctx("stackName", "RouterHostedUi"), {
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: process.env.CDK_DEFAULT_REGION },
  description: "Hosted test UI for the AgentCore Model Escalation Router (CloudFront + Cognito + Fargate)",
  runtimeArn,
  existingUserPoolId: ctx("existingUserPoolId"),
  existingAuthDomain: ctx("existingAuthDomain"),
  uiUrl: ctx("uiUrl"),
  domainPrefix: ctx("domainPrefix"),
  groupName: ctx("groupName", "router-users"),
  createGroup: ctx("createGroup", "true") === "true",
  mfa: ctx("mfa", "optional"),
  identityProviders: ctx("identityProviders", "COGNITO").split(",").map((s: string) => s.trim()).filter(Boolean),
  webAclArn: ctx("webAclArn"),
  authAtEdgeVersion: ctx("authAtEdgeVersion", "2.3.2"),
});
