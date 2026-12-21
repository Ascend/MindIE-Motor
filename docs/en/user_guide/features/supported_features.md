# Feature Support

This page summarizes the feature support status of the current MindIE Motor release. You can look up the availability of features by functional category, as well as the supported inference engines and deployment methods. Click a feature name to view its detailed usage documentation.

Note: POC means that the feature is available for trial in the current release but has not been officially released for commercial use. "—" in the support columns means that the feature is not yet supported.

<div id="feature-support" markdown="1">

## Inference and Scheduling

This category mainly includes PD disaggregation and request scheduling. By deploying Prefill instances and Decode instances separately, compute resource utilization is improved; through KV Cache pooling and affinity scheduling, KV Cache reuse is maximized and the amount of computation is reduced.

<div class="feature-support-table">
<table>
  <colgroup>
    <col class="feature-name">
    <col class="feature-status">
  </colgroup>
  <colgroup span="2"></colgroup>
  <colgroup span="2"></colgroup>
  <thead>
    <tr>
      <th scope="col" rowspan="2">Feature</th>
      <th scope="col" rowspan="2">Status</th>
      <th scope="colgroup" colspan="2">Inference Engine</th>
      <th scope="colgroup" colspan="2">Deployment Method</th>
    </tr>
    <tr>
      <th scope="col">vLLM Ascend</th>
      <th scope="col">SGLang</th>
      <th scope="col">K8s</th>
      <th scope="col">Docker only</th>
    </tr>
  </thead>
  <tbody>
    <tr>
      <td><a href="./inference_scheduling/pd_disaggregation.md">PD Disaggregation</a></td>
      <td>Available</td>
      <td>Supported</td>
      <td>Supported</td>
      <td>Supported</td>
      <td>Supported</td>
    </tr>
    <tr>
      <td><a href="./inference_scheduling/EPD_disaggregation.md">EPD Disaggregation</a></td>
      <td>Available</td>
      <td>Supported</td>
      <td>—</td>
      <td>Supported</td>
      <td>Supported</td>
    </tr>
    <tr>
      <td><a href="./inference_scheduling/dynamic_bucket.md">Dynamic Bucket Scheduling</a></td>
      <td>POC</td>
      <td>Supported</td>
      <td>—</td>
      <td>Supported</td>
      <td>Supported</td>
    </tr>
    <tr>
      <td><a href="./inference_scheduling/scheduler_policy_plugin.md">Quick Integration of a Custom Endpoint Selection Plugin</a></td>
      <td>Available</td>
      <td>Supported</td>
      <td>Supported</td>
      <td>Supported</td>
      <td>Supported</td>
    </tr>
    <tr>
      <td><a href="./inference_scheduling/kvcache_affinity.md">KV Cache Affinity Scheduling</a></td>
      <td>Available</td>
      <td>Supported</td>
      <td>Supported</td>
      <td>Supported</td>
      <td>Supported</td>
    </tr>
    <tr>
      <td><a href="./inference_scheduling/render.md">Render Tokenization Capability Deployment</a></td>
      <td>Available</td>
      <td>Supported</td>
      <td>—</td>
      <td>Supported</td>
      <td>Supported</td>
    </tr>
    <tr>
      <td><a href="./inference_scheduling/agent_hint.md">Agent Hint Session Affinity and Scheduling</a></td>
      <td>Available</td>
      <td>Supported</td>
      <td>—</td>
      <td>Supported</td>
      <td>Supported</td>
    </tr>
    <tr>
      <td><a href="./inference_scheduling/kv_cache_store/README.md">KV Pooling Capability Deployment</a></td>
      <td>Available</td>
      <td>Supported</td>
      <td>—</td>
      <td>Supported</td>
      <td>Supported</td>
    </tr>
    <tr>
      <td><a href="./inference_scheduling/kv_cache_store/kv_migration.md">KV Pooling Migration Capability</a></td>
      <td>Available</td>
      <td>Supported</td>
      <td>—</td>
      <td>Supported</td>
      <td>—</td>
    </tr>
    <tr>
      <td><a href="./inference_scheduling/max_tokens_adaptation.md">max_tokens Adaptation</a></td>
      <td>Available</td>
      <td>Supported</td>
      <td>—</td>
      <td>Supported</td>
      <td>Supported</td>
    </tr>
  </tbody>
</table>
</div>

## Scaling and Deployment

This category of features can automatically enable scaling to adjust the number of instances based on service load, adjust the number of instances manually, and shorten startup time through container snapshots or D2D weight loading.

<div class="feature-support-table">
<table>
  <colgroup>
    <col class="feature-name">
    <col class="feature-status">
  </colgroup>
  <colgroup span="2"></colgroup>
  <colgroup span="2"></colgroup>
  <thead>
    <tr>
      <th scope="col" rowspan="2">Feature</th>
      <th scope="col" rowspan="2">Status</th>
      <th scope="colgroup" colspan="2">Inference Engine</th>
      <th scope="colgroup" colspan="2">Deployment Method</th>
    </tr>
    <tr>
      <th scope="col">vLLM Ascend</th>
      <th scope="col">SGLang</th>
      <th scope="col">K8s</th>
      <th scope="col">Docker only</th>
    </tr>
  </thead>
  <tbody>
    <tr>
      <td><a href="./scaling_deployment/auto_scaling.md">Automatic Elastic Scaling</a></td>
      <td>Available</td>
      <td>Supported</td>
      <td>Supported</td>
      <td>Supported</td>
      <td>—</td>
    </tr>
    <tr>
      <td><a href="./scaling_deployment/manual_scaling.md">Manual Scaling</a></td>
      <td>Available</td>
      <td>Supported</td>
      <td>Supported</td>
      <td>Supported</td>
      <td>—</td>
    </tr>
    <tr>
      <td><a href="./scaling_deployment/container_snapshot.md">Container Snapshot</a></td>
      <td>Available</td>
      <td>Supported</td>
      <td>—</td>
      <td>Supported</td>
      <td>—</td>
    </tr>
    <tr>
      <td><a href="./scaling_deployment/startup_acceleration.md">D2D Weight Loading</a></td>
      <td>Available</td>
      <td>Supported</td>
      <td>—</td>
      <td>Supported</td>
      <td>Supported</td>
    </tr>
  </tbody>
</table>
</div>

## Fault and Recovery

This category of features is used to restore services when a fault occurs. Based on the actual fault scenario, instance rescheduling, faulty engine relaunch, and active/standby switchover can be performed to improve service reliability; the service health status can also be probed and request traffic controlled.

<div class="feature-support-table">
<table>
  <colgroup>
    <col class="feature-name">
    <col class="feature-status">
  </colgroup>
  <colgroup span="2"></colgroup>
  <colgroup span="2"></colgroup>
  <thead>
    <tr>
      <th scope="col" rowspan="2">Feature</th>
      <th scope="col" rowspan="2">Status</th>
      <th scope="colgroup" colspan="2">Inference Engine</th>
      <th scope="colgroup" colspan="2">Deployment Method</th>
    </tr>
    <tr>
      <th scope="col">vLLM Ascend</th>
      <th scope="col">SGLang</th>
      <th scope="col">K8s</th>
      <th scope="col">Docker only</th>
    </tr>
  </thead>
  <tbody>
    <tr>
      <td><a href="./fault_tolerance/request_rescheduler.md">Request Rescheduling</a></td>
      <td>Available</td>
      <td>Supported</td>
      <td>—</td>
      <td>Supported</td>
      <td>Supported</td>
    </tr>
    <tr>
      <td><a href="./fault_tolerance/instance_rescheduling.md">Instance Rescheduling</a></td>
      <td>Available</td>
      <td>Supported</td>
      <td>Supported</td>
      <td>Supported</td>
      <td>—</td>
    </tr>
    <tr>
      <td><a href="./fault_tolerance/engine_relaunch.md">Faulty Engine Relaunch (Enabled by Default)</a></td>
      <td>Available</td>
      <td>Supported</td>
      <td>Supported</td>
      <td>Supported</td>
      <td>Supported</td>
    </tr>
    <tr>
      <td><a href="./fault_tolerance/fast_recovery.md">Engine Fast Recovery</a></td>
      <td>Available</td>
      <td>Supported</td>
      <td>—</td>
      <td>Supported</td>
      <td>—</td>
    </tr>
    <tr>
      <td><a href="./fault_tolerance/scale_p2d.md">ScaleP2D Fault Recovery</a></td>
      <td>Available</td>
      <td>Supported</td>
      <td>—</td>
      <td>Supported</td>
      <td>—</td>
    </tr>
    <tr>
      <td><a href="./fault_tolerance/dp_scale_down.md">DP Domain Scale-Down</a></td>
      <td>Available</td>
      <td>Supported</td>
      <td>—</td>
      <td>Supported</td>
      <td>—</td>
    </tr>
    <tr>
      <td><a href="./fault_tolerance/standby.md">Active/Standby Switchover</a></td>
      <td>Available</td>
      <td>Supported</td>
      <td>Supported</td>
      <td>Supported</td>
      <td><a href="../deployment/docker/ha.md">Supported</a> (Controller / Coordinator active/standby)</td>
    </tr>
    <tr>
      <td><a href="./fault_tolerance/sim_inference.md">Virtual Inference Health Probe</a></td>
      <td>Available</td>
      <td>Supported</td>
      <td>Supported</td>
      <td>Supported</td>
      <td>Supported</td>
    </tr>
    <tr>
      <td><a href="./fault_tolerance/rate_limiting.md">Service Rate Limiting</a></td>
      <td>Available</td>
      <td>Supported</td>
      <td>Supported</td>
      <td>Supported</td>
      <td>Supported</td>
    </tr>
  </tbody>
</table>
</div>

## Maintenance, Testing, and Security

This category of features is used to check inference precision, trace request chains, and obfuscate data during inference, helping locate runtime issues and protect data.

<div class="feature-support-table">
<table>
  <colgroup>
    <col class="feature-name">
    <col class="feature-status">
  </colgroup>
  <colgroup span="2"></colgroup>
  <colgroup span="2"></colgroup>
  <thead>
    <tr>
      <th scope="col" rowspan="2">Feature</th>
      <th scope="col" rowspan="2">Status</th>
      <th scope="colgroup" colspan="2">Inference Engine</th>
      <th scope="colgroup" colspan="2">Deployment Method</th>
    </tr>
    <tr>
      <th scope="col">vLLM Ascend</th>
      <th scope="col">SGLang</th>
      <th scope="col">K8s</th>
      <th scope="col">Docker only</th>
    </tr>
  </thead>
  <tbody>
    <tr>
      <td><a href="./maintenance_testing_security/precision_detection.md">Precision Detection</a></td>
      <td>Available</td>
      <td>Supported</td>
      <td>—</td>
      <td>Supported</td>
      <td>Supported</td>
    </tr>
    <tr>
      <td><a href="./maintenance_testing_security/tracing.md">Tracing Capability Deployment</a></td>
      <td>Available</td>
      <td>Supported</td>
      <td>—</td>
      <td>Supported</td>
      <td>Supported</td>
    </tr>
    <tr>
      <td><a href="./maintenance_testing_security/data_obfuscation.md">Data Obfuscation Inference</a></td>
      <td>Available</td>
      <td>Supported</td>
      <td>—</td>
      <td>Supported</td>
      <td>Supported</td>
    </tr>
  </tbody>
</table>
</div>

</div>
