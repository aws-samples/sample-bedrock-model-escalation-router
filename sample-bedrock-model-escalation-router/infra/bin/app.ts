#!/usr/bin/env node
import * as cdk from "aws-cdk-lib";
import { EscalationRouterStack } from "../lib/escalation-router-stack";

const app = new cdk.App();

new EscalationRouterStack(app, "EscalationRouterStack", {
  env: {
    account: process.env.CDK_DEFAULT_ACCOUNT,
    region: process.env.CDK_DEFAULT_REGION,
  },
});
