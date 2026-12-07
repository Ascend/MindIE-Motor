// Copyright (c) Huawei Technologies Co., Ltd. 2026-2026. All Rights Reserved.
// MindIE-Motor is licensed under Mulan PSL v2.
// You can use this software according to the terms and conditions of the Mulan PSL v2.
// You may obtain a copy of Mulan PSL v2 at:
//         http://license.coscl.org.cn/MulanPSL2
// THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
// EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
// MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
// See the Mulan PSL v2 for more details.

#include "op_plugin/OpApiInterface.h"
#include "op_plugin/utils/op_api_common.h"

namespace op_api {
using npu_preparation = at_npu::native::OpPreparation;

at::Tensor crypto_nocheck(const at::Tensor &key, const at::Tensor &input, at::Tensor &output, const at::Tensor &iv,
    const at::Tensor &opConfig, at::Tensor &tagRefOptional, at::Tensor &aadRefOptional) {
    c10::SmallVector<int64_t> out_size = {1};
    at::ScalarType out_type = at::ScalarType::UInt32;
    auto options = c10::TensorOptions().device(c10::DeviceType::PrivateUse1).dtype(out_type);
    at::Tensor z = npu_preparation::apply_tensor_without_format(out_size, options);

    EXEC_NPU_CMD(aclnnCrypto, key, input, output, iv, opConfig, tagRefOptional, aadRefOptional, z);
    return z;
}
at::Tensor crypto(const at::Tensor &key, const at::Tensor &input, at::Tensor &output, const at::Tensor &iv,
    const at::Tensor &opConfig, at::Tensor &tagRefOptional, at::Tensor &aadRefOptional) {
    return crypto_nocheck(key, input, output, iv, opConfig, tagRefOptional, aadRefOptional);
}
} // namespace acl_op
