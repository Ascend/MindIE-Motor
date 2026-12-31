# Feature Support

This page summarizes the feature support of the current MindIE Motor version. You can query the availability status of features by function category, as well as the supported inference engines and deployment modes. Click a feature name to view the detailed feature usage instructions.

Note: POC indicates that the feature can be tried in the current version but has not been officially released. "—" in the Support column indicates not yet supported.

<div id="feature-support" markdown="1">

## Inference and Scheduling

These features mainly include PD disaggregation and request scheduling. By deploying Prefill instances and Decode instances separately, computing resource utilization efficiency is improved. Through KV Cache pooling and affinity scheduling, KV Cache reuse is maximized and the computing workload is reduced.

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
      <th scope="colgroup" colspan="2">Deployment Mode</th>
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
      <td><a href="../../../zh/user_guide/features/inference_scheduling/pd_disaggregation.md">PD disaggregation</a></td>
      <td>Available</td>
      <td>Supported</td>
      <td>Supported</td>
      <td>Supported</td>
      <td>Supported</td>
    </tr>
    <tr>
      <td><a href="../../../zh/user_guide/features/inference_scheduling/EPD_disaggregation.md">EPD disaggregation</a></td>
      <td>Available</td>
      <td>Supported</td>
      <td>—</td>
      <td>Supported</td>
      <td>Supported</td>
    </tr>
    <tr>
      <td><a href="../../../zh/user_guide/features/inference_scheduling/dynamic_bucket.md">Dynamic bucket scheduling</a></td>
      <td>POC</td>
      <td>Supported</td>
      <td>—</td>
      <td>Supported</td>
      <td>Supported</td>
    </tr>
    <tr>
      <td><a href="../../../zh/user_guide/features/inference_scheduling/scheduler_policy_plugin.md">Quick integration of custom scheduling policy plugins</a></td>
      <td>Available</td>
      <td>Supported</td>
      <td>Supported</td>
      <td>Supported</td>
      <td>Supported</td>
    </tr>
    <tr>
      <td><a href="../../../zh/user_guide/features/inference_scheduling/kvcache_affinity.md">KV Cache affinity scheduling</a></td>
      <td>Available</td>
      <td>Supported</td>
      <td>Supported</td>
      <td>Supported</td>
      <td>Supported</td>
    </tr>
    <tr>
      <td><a href="../../../zh/user_guide/features/inference_scheduling/render.md">Render tokenization deployment</a></td>
      <td>Available</td>
      <td>Supported</td>
      <td>—</td>
      <td>Supported</td>
      <td>Supported</td>
    </tr>
    <tr>
      <td><a href="../../../zh/user_guide/features/inference_scheduling/agent_hint.md">Agent Hint session affinity and scheduling</a></td>
      <td>Available</td>
      <td>Supported</td>
      <td>—</td>
      <td>Supported</td>
      <td>Supported</td>
    </tr>
    <tr>
      <td><a href="../../../zh/user_guide/features/inference_scheduling/kv_cache_store/README.md">KV pooling capability deployment</a></td>
      <td>Available</td>
      <td>Supported</td>
      <td>—</td>
      <td>Supported</td>
      <td>Supported</td>
    </tr>
    <tr>
      <td><a href="../../../zh/user_guide/features/inference_scheduling/kv_cache_store/kv_migration.md">KV pooling migration capability</a></td>
      <td>Available</td>
      <td>Supported</td>
      <td>—</td>
      <td>Supported</td>
      <td>—</td>
    </tr>
    <tr>
      <td><a href="../../../zh/user_guide/features/inference_scheduling/max_tokens_adaptation.md">max_tokens adaptation</a></td>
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

These features can automatically enable scaling to adjust the number of instances based on the service load, or manually adjust the number of instances, and shorten the startup time through container snapshots or D2D weight loading.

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
      <th scope="colgroup" colspan="2">Deployment Mode</th>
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
      <td><a href="../../../zh/user_guide/features/scaling_deployment/auto_scaling.md">Automatic elastic scaling</a></td>
      <td>Available</td>
      <td>Supported</td>
      <td>Supported</td>
      <td>Supported</td>
      <td>—</td>
    </tr>
    <tr>
      <td><a href="../../../zh/user_guide/features/scaling_deployment/manual_scaling.md">Manual scaling</a></td>
      <td>Available</td>
      <td>Supported</td>
      <td>Supported</td>
      <td>Supported</td>
      <td>—</td>
    </tr>
    <tr>
      <td><a href="../../../zh/user_guide/features/scaling_deployment/container_snapshot.md">Container snapshot</a></td>
      <td>Available</td>
      <td>Supported</td>
      <td>—</td>
      <td>Supported</td>
      <td>—</td>
    </tr>
    <tr>
      <td><a href="../../../zh/user_guide/features/scaling_deployment/startup_acceleration.md">D2D weight loading</a></td>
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

These features are used to recover services when a fault occurs. Based on the actual fault scenario, instance rescheduling, faulty engine restart, and active/standby switchover can be performed to improve service reliability; the service health status can also be detected and request traffic controlled at the same time.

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
      <th scope="colgroup" colspan="2">Deployment Mode</th>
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
      <td><a href="../../../zh/user_guide/features/fault_tolerance/request_rescheduler.md">Request rescheduling</a></td>
      <td>Available</td>
      <td>Supported</td>
      <td>—</td>
      <td>Supported</td>
      <td>Supported</td>
    </tr>
    <tr>
      <td><a href="../../../zh/user_guide/features/fault_tolerance/instance_rescheduling.md">Instance rescheduling</a></td>
      <td>Available</td>
      <td>Supported</td>
      <td>Supported</td>
      <td>Supported</td>
      <td>—</td>
    </tr>
    <tr>
      <td><a href="../../../zh/user_guide/features/fault_tolerance/engine_relaunch.md">Faulty engine restart (effective by default)</a></td>
      <td>Available</td>
      <td>Supported</td>
      <td>Supported</td>
      <td>Supported</td>
      <td>Supported</td>
    </tr>
    <tr>
      <td><a href="../../../zh/user_guide/features/fault_tolerance/fast_recovery.md">Fast engine recovery</a></td>
      <td>Available</td>
      <td>Supported</td>
      <td>—</td>
      <td>Supported</td>
      <td>—</td>
    </tr>
    <tr>
      <td><a href="../../../zh/user_guide/features/fault_tolerance/scale_p2d.md">ScaleP2D fault recovery</a></td>
      <td>Available</td>
      <td>Supported</td>
      <td>—</td>
      <td>Supported</td>
      <td>—</td>
    </tr>
    <tr>
      <td><a href="../../../zh/user_guide/features/fault_tolerance/dp_scale_down.md">DP domain scale-in</a></td>
      <td>Available</td>
      <td>Supported</td>
      <td>—</td>
      <td>Supported</td>
      <td>—</td>
    </tr>
    <tr>
      <td><a href="../../../zh/user_guide/features/fault_tolerance/standby.md">Active/standby switchover feature</a></td>
      <td>Available</td>
      <td>Supported</td>
      <td>Supported</td>
      <td>Supported</td>
      <td><a href="../deployment/docker/ha.md">Supported</a> (Controller / Coordinator active/standby)</td>
    </tr>
    <tr>
      <td><a href="../../../zh/user_guide/features/fault_tolerance/sim_inference.md">Virtual inference health probing</a></td>
      <td>Available</td>
      <td>Supported</td>
      <td>Supported</td>
      <td>Supported</td>
      <td>Supported</td>
    </tr>
    <tr>
      <td><a href="../../../zh/user_guide/features/fault_tolerance/rate_limiting.md">Service rate limiting</a></td>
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

These features are used to check inference precision, trace request links, and obfuscate data during inference, helping locate running problems and protect data.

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
      <th scope="colgroup" colspan="2">Deployment Mode</th>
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
      <td><a href="../../../zh/user_guide/features/maintenance_testing_security/precision_detection.md">Precision detection feature</a></td>
      <td>Available</td>
      <td>Supported</td>
      <td>—</td>
      <td>Supported</td>
      <td>Supported</td>
    </tr>
    <tr>
      <td><a href="../../../zh/user_guide/features/maintenance_testing_security/tracing.md">Tracing capability deployment</a></td>
      <td>Available</td>
      <td>Supported</td>
      <td>—</td>
      <td>Supported</td>
      <td>Supported</td>
    </tr>
    <tr>
      <td><a href="../../../zh/user_guide/features/maintenance_testing_security/data_obfuscation.md">Data obfuscation inference</a></td>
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
