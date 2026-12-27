// SPDX-License-Identifier: GPL-2.0-or-later
/*
 * Minimal out-of-tree module used by the kernel-harness kbuild recipe
 * template. It prints a configurable greeting at load time.
 */

#include <linux/init.h>
#include <linux/kernel.h>
#include <linux/module.h>

static char *greeting = "hello";
module_param(greeting, charp, 0444);
MODULE_PARM_DESC(greeting, "Greeting printed at module load");

static int __init
example_kbuild_init(void)
{
	pr_info("example_kbuild: %s\n", greeting);
	return (0);
}

static void __exit
example_kbuild_exit(void)
{
	pr_info("example_kbuild: unloaded\n");
}

module_init(example_kbuild_init);
module_exit(example_kbuild_exit);

MODULE_AUTHOR("kernel-harness example");
MODULE_DESCRIPTION("Example out-of-tree kernel module");
MODULE_LICENSE("GPL");
