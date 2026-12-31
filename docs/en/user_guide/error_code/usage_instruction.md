# Usage Instructions

This document describes the composition of error codes. The error code is a 12-character code consisting, in order, of four segments: product name, component, level, and error code value. It can be used to locate the product and component a problem belongs to, and is intended for developers and O&M personnel who need to parse error codes.

Taking the error code MIE03E000001 as an example, the meaning of each segment is shown in [Table 1](#table1121312172367).

**Table 1**<a name="table1121312172367"></a> Meaning of each error code segment

|Error code field|Meaning|Description|
|--|--| --|
|MIE|Product name (3 characters)|Abbreviation of MindIE|
|03|Component (2 characters)|Component code; the component codes are as follows:<ul><li>03: MindIE Motor component</li><li>05: MindIE LLM component</li><li>06: MindIE SD component</li></ul>|
|E|Level (1 character)|Error|
|000001|Error code value (6 characters)|The component's internal hexadecimal error code|
