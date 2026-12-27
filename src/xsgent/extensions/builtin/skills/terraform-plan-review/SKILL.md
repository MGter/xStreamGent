---
name: terraform-plan-review
description: 只读审查 Terraform plan -json 变更并标出销毁与有状态资源风险
---

1. 仅执行只读预览命令（如 `terraform validate`、`terraform plan -out=tfplan`、`terraform show -json tfplan`），严禁执行 `terraform apply` 或 `terraform destroy`。
2. 解析 `plan -json` 中的 `resource_changes`，统计新增（add）、变更（change）、销毁（destroy）、重建（replace）数量，不要把整份原始 JSON 直接倾倒到对话中。
3. 重点高亮高风险变更：任何数据库、存储桶、磁盘卷、VPC/网络核心、IAM/KMS/密钥或 Kubernetes 集群的销毁（delete）与重建（replace）必须单独列出并说明数据丢失或服务中断风险。
4. 给出清晰审查结论：是否包含破坏性变更、建议人工确认的项、以及必要的备份/回滚检查清单。
