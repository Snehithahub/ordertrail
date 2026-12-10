# Cheap throwaway demo stack. Destroy it when done (terraform destroy -var-file=example.tfvars).
region              = "ap-south-1"
deletion_protection = false
db_multi_az         = false
nat_per_az          = false
asg_min             = 2
asg_desired         = 2
asg_max             = 4
