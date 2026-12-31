# MindIE Motor Error Code Reference

This document describes the MindIE Motor error codes, explaining the meaning of each error code segment and the fault symptom, fault cause, and fault locating method of each error code. It is intended for users who need to locate and handle MindIE Motor running exceptions.

## Error Code Display Description

The last 6 digits of a MindIE Motor component error code, in hexadecimal. Taking 100201 as an example, the meaning of each segment is shown in [Table 1](#table172676258115).

**Table 1**<a name='table172676258115'></a> Description of error code segments

|Error Code Field|Description|
|--|--|
|10 (first 2 digits)|Sub-component code. Sub-component codes: <br/><ul><li>10: ms-controller</li><li>20: ms-coordinator</li><li>30: ms-deployer</li><li>40: ms-common (including HTTPServer)</li></ul>|
|02 (middle 2 digits)|Feature code.|
|01 (last 2 digits)|Error type. Codes: <br/><ul><li>00: EXCEPTION, exception caught; for the specific error, see the exception print information.</li><li>01: INVALID_INPUT, parameters input externally are invalid.</li><li>02: INVALID_PARAMETER, parameter validation error, not external input.</li><li>03: OUT_OF_RANGE, out of range; the attempted operation exceeds the valid range.</li><li>04: OPERATION_REPEAT, repeated operation. The entity to be created/inserted (for example, a file or directory) already exists, or the entity to be operated (setting a status, and so on) has already been operated on.</li><li>05: NOT_FOUND, certain entities not found (for example, files, directories, requests, or methods).</li><li>06: RESOURCE_LIMIT, a resource value has reached the set threshold (maximum or minimum).</li><li>07: RESOURCE_EXHAUSTED, resources are exhausted. Physical resources; CPU, disk space, and memory space overloaded, and so on. For example: memory application failure.</li><li>08: DEADLINE_EXCEEDED, the deadline has passed. Operation timeout, network link delay (time_out).</li><li>09: UNREACHABLE, communication link interrupted.</li><li>0A: CALL_ERROR, an external error caused by a failure of the internal logic of an executed function; the error cause is diverse, and the error information inside the executed function needs to be referenced.</li><li>0B: UNAVAILABLE, the service or resource is not supported or unavailable (in status or function).</li><li>0C: FAILED_PRECONDITION, the current system state rejects the operation. For example: the directory to be deleted is not empty.</li><li>0D: PENDING, the operation is interrupted, possibly due to a concurrency problem or an abnormal exit.</li><li>0E: DATA_LOSS, unrecoverable data loss or corruption.</li><li>0F: UNAUTHENTICATED, the request has no valid authentication credentials.</li><li>10: PERMISSION_DENIED, no operation permission.</li></ul>|

## MIE03E400008

**Fault Symptom**

HTTPServer communication timeout; connection establishment fails and request execution fails.

**Fault Cause**

The waiting time exceeds the set latency.

**Fault Locating Method**

Check whether the requested service has been started.

**Recommended Debugging Method**

Try to execute the request again, or restart the service.

## MIE03E400002

**Fault Symptom**

HTTPServer parameter validation error; the HTTPServer of the corresponding sub-component fails to start.

**Fault Cause**

An error occurs when setting the context validation mode.

**Fault Locating Method**

Check which specific parameters failed validation after "failed" in the fault log, and try to locate the problem based on the parameters.

## MIE03E400009

**Fault Symptom**

HTTPServer communication failure; connection establishment fails and request execution fails.

**Fault Cause**

The communication link is interrupted.

**Fault Locating Method**

Check the Boost status code of the connection establishment failure, and locate the failure cause based on the status code.

## MIE03E400006

**Fault Symptom**

HTTPServer resources are limited; connection establishment fails.

**Fault Cause**

The number of HTTPServer connections has reached the set upper limit.

**Fault Locating Method**

Check the number of connections and whether there are repeated connections.

## MIE03E400007

**Fault Symptom**

HTTPServer initialization memory application failure; the HTTPServer of the corresponding sub-component fails to start.

**Fault Cause**

Memory application fails during HTTPServer initialization, usually a failure to create a session or listener.

**Fault Locating Method**

Check whether memory resources are exhausted.

## MIE03E400005

**Fault Symptom**

The HTTPServer configuration file does not exist; the HTTPServer of the corresponding sub-component fails to start.

**Fault Cause**

The certificate/key file is missing from the HTTPServer.

**Fault Locating Method**

Check whether the certificate path is configured correctly.

## MIE03E400001

**Fault Symptom**

HTTPServer configuration items are invalid; the HTTPServer of the corresponding sub-component fails to start, and the sub-component fails to start.

**Fault Cause**

The key added in the HTTPServer is invalid.

**Fault Locating Method**

Check whether the certificate file is correct.

## MIE03E100005,MIE03E100305,MIE03E100405,MIE03E100505,MIE03E100705,MIE03E100805,MIE03E100905,MIE03E100B05,MIE03E100D05,MIE03E100F05

**Fault Symptom**

The Controller cannot find the requested resource; request execution fails.

**Fault Cause**

The resource (such as a node or request) is not found.

**Fault Locating Method**

Check the request parameters reported in the logs.

## MIE03E100007,MIE03E100207,MIE03E100307,MIE03E100407,MIE03E100707,MIE03E100907,MIE03E100C07,MIE03E100D07,MIE03E101007

**Fault Symptom**

Controller memory application failure; the Controller fails to start.

**Fault Cause**

A memory application failure occurs inside the Controller component, possibly because insufficient system resources cause object or thread creation to fail.

**Fault Locating Method**

Check whether memory resources are exhausted.

## MIE03E10000A,MIE03E10010A,MIE03E10060A,MIE03E10070A,MIE03E10090A,MIE03E100B0A,MIE03E100C0A,MIE03E100F0A,MIE03E10100A

**Fault Symptom**

Controller internal logic execution failure; service execution fails.

**Fault Cause**

A fault log triggered by internal logic failure; for the specific fault cause, see the nearby lower-level logs.

**Fault Locating Method**

Submit an ISSUE.

## MIE03E100404,MIE03E100C04

**Fault Symptom**

Controller resource repeated operation; request execution fails.

**Fault Cause**

A node is registered repeatedly or a URL handler is registered repeatedly.

**Fault Locating Method**

Refer to the request parameters reported in the logs, or submit an ISSUE.

## MIE03E100501,MIE03E100601,MIE03E100701,MIE03E100801,MIE03E100901,MIE03E100A01,MIE03E100C01,MIE03E100D01

**Fault Symptom**

Controller input configuration is invalid; the Controller component fails to start.

**Fault Cause**

Certain configuration items in the input configuration file do not exist or are invalid.

**Fault Locating Method**

Check the configuration items reported as errors in the logs.

## MIE03E100500,MIE03E100700,MIE03E100900,MIE03E100A00,MIE03E100B00,MIE03E100D00,MIE03E100F00

**Fault Symptom**

Controller caught exception; service execution fails.

**Fault Cause**

Usually an exception caught when handling JSON and string conversion.

**Fault Locating Method**

View the thrown exception information and submit an ISSUE.

## MIE03E100702,MIE03E100802,MIE03E100B02,MIE03E100F02

**Fault Symptom**

Controller parameter validation error; request execution fails.

**Fault Cause**

The returned response fails validation or there are null value exceptions.

**Fault Locating Method**

View the response information or validation information in the error logs.

## MIE03E10070B,MIE03E10090B,MIE03E100F0B

**Fault Symptom**

The Controller's current resource is unavailable; request execution fails.

**Fault Cause**

The node status is unavailable, or the method/hardware type is not supported.

**Fault Locating Method**

View the printed information such as resource IDs, IPs, or types.

## MIE03E100706,MIE03E100906,MIE03E100D06

**Fault Symptom**

Controller resources are limited; request execution fails.

**Fault Cause**

The number of nodes or groups exceeds the set upper limit.

**Fault Locating Method**

Try to query the current Group and Node information, or submit an ISSUE.

## MIE03E100709,MIE03E100B09,MIE03E100E09,MIE03E100F09

**Fault Symptom**

Controller communication failure; request execution fails.

**Fault Cause**

Sending an HTTP request inside the Controller component fails, possibly a connection interruption or an invalid request body.

**Fault Locating Method**

Try to execute the request again or restart the service.

## MIE03E20000A,MIE03E20010A,MIE03E20030A,MIE03E20050A,MIE03E20060A,MIE03E200B0A,MIE03E200C0A,MIE03E20170A,MIE03E20190A

**Fault Symptom**

Coordinator internal logic failure; service execution fails.

**Fault Cause**

A fault log triggered by internal logic failure; for the specific fault cause, see the lower-level logs.

**Fault Locating Method**

Submit an ISSUE.

## MIE03E200101,MIE03E200501,MIE03E200601,MIE03E200901,MIE03E200A01,MIE03E200C01,MIE03E201301,MIE03E201701,MIE03E201801

**Fault Symptom**

Coordinator input configuration is invalid; the Coordinator fails to start.

**Fault Cause**

Certain configuration items in the Coordinator input configuration file do not exist or are invalid.

**Fault Locating Method**

Check the configuration items reported as errors in the logs, and modify the reported user\_config.json configuration items according to the [user_config.json Configuration File Complete Parameter Description](../../../zh/user_guide/configuration/config_reference.md#motor_coordinator_config).

## MIE03E200100,MIE03E200600,MIE03E200700,MIE03E200A00,MIE03E200B00,MIE03E200C00,MIE03E201400

**Fault Symptom**

Coordinator caught exception; service execution fails.

**Fault Cause**

Usually exceptions during initialization when handling JSON, cluster instance exceptions, and request exceptions.

**Fault Locating Method**

Try to locate based on the thrown exception information, or submit an ISSUE.

## MIE03E200204,MIE03E200C04,MIE03E201404

**Fault Symptom**

Coordinator resource repeated operation; request execution fails.

**Fault Cause**

Cluster management repeatedly adds instance IDs/request IDs.

**Fault Locating Method**

Internal resource requests executed repeatedly; submit an ISSUE.

## MIE03E200305,MIE03E200505,MIE03E200605,MIE03E200A05,MIE03E200C05,MIE03E200D05,MIE03E200F05,MIE03E201005,MIE03E201105,MIE03E201205,MIE03E201305,MIE03E201405,MIE03E201505,MIE03E201605,MIE03E201905

**Fault Symptom**

The Coordinator cannot find the requested resource; request execution fails.

**Fault Cause**

Resources such as nodes/connections/requests are not found.

**Fault Locating Method**

Submit an ISSUE.

## MIE03E200409,MIE03E200509,MIE03E200609,MIE03E200709,MIE03E200809,MIE03E200B09,MIE03E200C09,MIE03E200E09,MIE03E200F09,MIE03E201409,MIE03E201509,MIE03E201609

**Fault Symptom**

Coordinator communication failure; request execution fails.

**Fault Cause**

The HTTP request body is invalid or communication fails.

**Fault Locating Method**

Try to execute the request again or restart the service.

## MIE03E200506,MIE03E200F06

**Fault Symptom**

Coordinator resources are limited; request execution fails.

**Fault Cause**

The HttpClientAsync connection upper limit or the request retry upper limit is reached.

**Fault Locating Method**

Try to execute the request again or restart the service.

## MIE03E200502,MIE03E200602,MIE03E201502,MIE03E201902

**Fault Symptom**

Coordinator parameter validation error; service execution fails.

**Fault Cause**

Failure to set the TLS context during initialization / failure to read the computed token result from the Server.

**Fault Locating Method**

Submit an ISSUE.

## MIE03E20070D

**Fault Symptom**

Coordinator operation interrupted; request execution fails.

**Fault Cause**

Asynchronous processing has not finished, and DoWriteFinishRes and DoWriteChunk arrive at the same time.

**Fault Locating Method**

Try to execute the request again or restart the service.

## MIE03E200A0B,MIE03E200D0B,MIE03E200F0B,MIE03E20110B,MIE03E20120B,MIE03E20130B,MIE03E20190B,MIE03E201A0B

**Fault Symptom**

The Coordinator's current configuration/resource is unavailable; request execution fails.

**Fault Cause**

The current configuration is unavailable / node connection fails / the current node is unavailable / no available node.

**Fault Locating Method**

Submit an ISSUE.

## MIE03E201008

**Fault Symptom**

Coordinator communication timeout; service execution fails.

**Fault Cause**

Request scheduling / inference / first token / tokenizer timeout.

**Fault Locating Method**

Try to execute the request again or restart the service.

## MIE03E300001,MIE03E300101,MIE03E300301,MIE03E300401,MIE03E300501,MIE03E300601,MIE03E300701

**Fault Symptom**

Deployer input configuration is invalid; the Deployer fails to start.

**Fault Cause**

Certain configuration items in the Deployer input configuration file do not exist or are invalid.

**Fault Locating Method**

Check the configuration items in user\_config.json and the corresponding configuration files based on the log errors.

## MIE03E30000B,MIE03E30040B

**Fault Symptom**

The Deployer's current type is not supported; Deployer execution fails.

**Fault Cause**

The currently unsupported hardware type / deployment parameter settings.

**Fault Locating Method**

Modify the reported user\_config.json/env.json configuration items according to the [user_config.json Configuration File Complete Parameter Description](../../../zh/user_guide/configuration/config_reference.md).

## MIE03E300006,MIE03E300306,MIE03E300406

**Fault Symptom**

Deployer resources are limited; the Deployer request fails to execute.

**Fault Cause**

The number of instances exceeds the upper limit.

**Fault Locating Method**

Check whether the passed-in user\_config.json configuration is correct, and modify it.

## MIE03E300009

**Fault Symptom**

Deployer communication failure; the Deployer request fails to execute.

**Fault Cause**

Sending the K8s request fails.

**Fault Locating Method**

Check the passed-in user\_config.json configuration, and try to execute the request again or restart the service.

## MIE03E30000A,MIE03E30030A,MIE03E30040A,MIE03E30060A,MIE03E30070A

**Fault Symptom**

Deployer internal logic failure; Deployer service execution fails.

**Fault Cause**

A fault log triggered by internal logic failure; for the specific fault cause, see the nearby lower-level logs.

**Fault Locating Method**

Submit an ISSUE.

## MIE03E300002

**Fault Symptom**

Deployer parameter validation error; Deployer service execution fails.

**Fault Cause**

K8s response parameter validation failure.

**Fault Locating Method**

Submit an ISSUE.

## MIE03E300005,MIE03E300205,MIE03E300305,MIE03E300505,MIE03E300605,MIE03E300705

**Fault Symptom**

The configuration file required by the Deployer does not exist; the Deployer fails to start.

**Fault Cause**

The configuration file is missing when the Deployer starts executing.

**Fault Locating Method**

Check whether the configuration file path is correctly specified according to [deploy.py Usage](https://gitcode.com/Ascend/MindIE-Motor/blob/master/examples/deployer/README.md#deploypy使用方法) and [Configuration File Description](https://gitcode.com/Ascend/MindIE-Motor/blob/master/examples/deployer/README.md#配置文件说明).

## MIE03E300007

**Fault Symptom**

Deployer resource application failure; the Deployer fails to start.

**Fault Cause**

Failure when creating a thread instance.

**Fault Locating Method**

Check whether memory resources are exhausted.

## MIE03E300204,MIE03E300304,MIE03E300404

**Fault Symptom**

Deployer resource repeated operation; the Deployer request fails to execute.

**Fault Cause**

The inference service creator / inference service is repeatedly inserted / created.

**Fault Locating Method**

Internal resources registered repeatedly; submit an ISSUE.

## MIE03E300400

**Fault Symptom**

Deployer caught exception; Deployer service execution fails.

**Fault Cause**

String processing exception when initializing the configuration.

**Fault Locating Method**

View the exception cause and modify the configuration file.
