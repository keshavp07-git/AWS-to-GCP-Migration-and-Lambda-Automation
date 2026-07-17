# AWS → GCP Migration: VPC Networking Architecture

## Overview

This document describes the migration of a highly-available VPC networking
architecture from **AWS** to **Google Cloud Platform (GCP)**. The original
AWS design uses a Bastion Host pattern across two Availability Zones with
public/private subnets, an Internet Gateway, and NAT Gateways. The target
GCP design replicates the same security posture using Cloud Router, Cloud
NAT, and VPC Firewall Rules.

![AWS to GCP Migration Architecture Diagram](./aws-to-gcp-migration-diagram.png)

---

## 1. Source Architecture — AWS

**Pattern:** High Availability VPC with Bastion Host

| Component            | Purpose                                                        |
|-----------------------|------------------------------------------------------------------|
| VPC                   | Isolated network spanning 2 Availability Zones                  |
| Internet Gateway (IGW)| Provides internet access to public subnets                      |
| Public Subnet (AZ1/AZ2)| Hosts Bastion Host and NAT Gateways                            |
| Private Subnet (AZ1/AZ2)| Hosts application EC2 instances, MySQL DB, and Cache node     |
| Bastion Host Security Group | Restricts SSH/admin access into private EC2 instances     |
| VPC NAT Gateway (per AZ)| Allows private subnet outbound internet access (no inbound)   |
| Route Tables          | Route public subnet traffic to IGW, private subnet traffic to NAT|
| Amazon EC2            | Application compute in each AZ                                  |
| MySQL DB Instance     | Relational database (AZ1 private subnet)                        |
| Cache Node            | In-memory cache (AZ2 private subnet)                             |

**Key characteristics:**
- Redundant NAT Gateways (one per AZ) for high availability
- Bastion host is the single controlled entry point for administrative access
- Private subnets have no direct route to the internet
- CIDR blocks segmented per subnet (e.g., `172.16.0.0`, `172.16.1.0`, `172.16.2.0`)

---

## 2. Target Architecture — GCP

**Pattern:** VPC with Bastion Host, Cloud NAT, and Cloud Router

| Component               | Purpose                                                        |
|---------------------------|------------------------------------------------------------------|
| Virtual Private Cloud (VPC)| Isolated network containing all subnets                        |
| Public Subnet 1 / 2        | Hosts the Bastion Host                                          |
| Private Subnet 1 / 2       | Hosts the Private Instance (application/data workloads)         |
| Cloud Firewall Rules        | Replaces AWS Security Groups; controls ingress/egress at instance level |
| Bastion Host                | Single controlled entry point, same role as AWS bastion         |
| Private Instance            | Equivalent of AWS private EC2 instance                          |
| Cloud Router                | Manages dynamic routing and BGP; required for Cloud NAT         |
| Cloud NAT                   | Provides outbound-only internet access to private instances (no inbound), same role as AWS NAT Gateway |
| Internet                    | External access point, gated by firewall rules                  |

**Traffic flow:**
1. Inbound: Internet → Cloud Firewall Rules → Bastion Host → Cloud Firewall Rules → Private Instance
2. Outbound: Private Instance → Cloud Router → Cloud NAT → Internet

---

## 3. Component Mapping (AWS → GCP)

| AWS Component            | GCP Equivalent          |
|----------------------------|----------------------------|
| VPC                        | VPC (Virtual Private Cloud) |
| Internet Gateway           | Implicit default internet route (via VPC) |
| Public / Private Subnet    | Public / Private Subnet (same concept) |
| Security Group             | Cloud Firewall Rules (VPC-level, tag/instance-based) |
| Bastion Host (EC2)         | Bastion Host (Compute Engine VM) |
| NAT Gateway                | Cloud NAT |
| Route Table                | Cloud Router + implicit VPC routes |
| Amazon EC2                 | Compute Engine instance |
| Amazon RDS (MySQL)         | Cloud SQL for MySQL |
| Cache Node (ElastiCache)   | Memorystore |
| Availability Zone          | Zone within a GCP Region |

---

## 4. Migration Steps

1. **Network foundation**
   - Create the GCP VPC (custom mode) to mirror the AWS CIDR plan.
   - Create Public Subnet 1/2 and Private Subnet 1/2 in the target region(s), one pair per zone for HA.

2. **Routing & NAT**
   - Create a Cloud Router in the region.
   - Attach a Cloud NAT gateway to the Cloud Router to give private subnet instances outbound-only internet access (replaces AWS NAT Gateway).

3. **Bastion host**
   - Provision a Compute Engine VM in Public Subnet 1 as the Bastion Host.
   - Restrict access via Cloud Firewall Rules (source IP allow-list) — replaces the AWS bastion security group.

4. **Firewall rules**
   - Recreate AWS security group rules as GCP Cloud Firewall Rules:
     - Allow SSH (22) to Bastion Host from trusted IP ranges only.
     - Allow SSH/app ports from Bastion Host to Private Instances only.
     - Deny all other ingress to private subnets.

5. **Private workloads**
   - Migrate EC2 workloads to Compute Engine instances in the private subnets.
   - Migrate MySQL (RDS) → Cloud SQL for MySQL, using Private IP/VPC peering.
   - Migrate Cache node (ElastiCache) → Memorystore.

6. **Validation**
   - Confirm private instances have no public IP and can only reach the internet via Cloud NAT.
   - Confirm administrative access is only possible through the Bastion Host.
   - Test failover across zones.

7. **Cutover**
   - Update DNS/application endpoints to point to GCP resources.
   - Decommission AWS resources once GCP environment is validated.

---

## 5. Security Notes

- No private instance should have a public IP in either architecture.
- The Bastion Host is the only host allowed to receive inbound SSH from the internet; all other access is denied by firewall rules.
- Cloud NAT (like AWS NAT Gateway) is outbound-only — it does not accept unsolicited inbound connections.
- Recommend enabling Cloud NAT logging and VPC Flow Logs for parity with AWS VPC Flow Logs / CloudTrail.

---

## 6. Open Items / Next Steps

- [ ] Finalize target GCP region/zone selection for HA parity with AWS AZ1/AZ2
- [ ] Map exact CIDR ranges from AWS route tables to GCP subnet ranges
- [ ] Decide Cloud SQL private IP peering vs. Private Service Connect
- [ ] Define IAM roles equivalent to AWS IAM instance profiles for EC2/Compute Engine
